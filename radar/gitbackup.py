"""Optional snapshot backup to a private GitHub repo.

Render's free web service has an ephemeral filesystem and may restart at any
time. When XR_BACKUP_REPO / XR_BACKUP_TOKEN are set (on Render), we store a
small tar.gz snapshot (SQLite DB + Playwright cookie state) in that private
repo and restore it on the next boot.

This is deliberately off for normal local use: no env vars → no network calls.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import sqlite3
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


log = logging.getLogger("radar.backup")
API = "https://api.github.com"
REMOTE_PATH = "backup/snapshot.tar.gz"


def backup_config() -> dict[str, Any] | None:
    repo = (os.environ.get("XR_BACKUP_REPO") or "").strip().strip("/")
    token = (os.environ.get("XR_BACKUP_TOKEN") or "").strip()
    if not repo or not token:
        return None
    try:
        interval = max(60, int(os.environ.get("XR_BACKUP_INTERVAL", "300")))
    except ValueError:
        interval = 300
    return {
        "repo": repo,
        "token": token,
        "branch": (os.environ.get("XR_BACKUP_BRANCH") or "main").strip() or "main",
        "interval": interval,
    }


def _request(
    url: str,
    token: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: int = 40,
) -> tuple[int, bytes]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "xianyu-radar-backup",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read(1000)


def _contents_url(repo: str) -> str:
    return f"{API}/repos/{repo}/contents/{urllib.parse.quote(REMOTE_PATH, safe='/')}"


def _download_snapshot(cfg: dict[str, Any]) -> bytes | None:
    url = _contents_url(cfg["repo"]) + "?" + urllib.parse.urlencode({"ref": cfg["branch"]})
    status, body = _request(url, cfg["token"])
    if status == 404:
        return None
    if status != 200:
        log.warning("backup: could not read remote snapshot (HTTP %s): %s", status, body[:160])
        return None
    try:
        info = json.loads(body)
        return base64.b64decode(info["content"])
    except Exception as error:  # noqa: BLE001
        log.warning("backup: invalid remote snapshot metadata: %s", error)
        return None


def _extract_snapshot(blob: bytes, data_dir: Path) -> bool:
    data_dir.mkdir(parents=True, exist_ok=True)
    allowed = {"radar.db", "browser-state.json"}
    restored_db = False
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
            for member in archive.getmembers():
                name = Path(member.name).name
                if not member.isfile() or name not in allowed or member.size > 50_000_000:
                    continue
                source = archive.extractfile(member)
                if source is None:
                    continue
                target = data_dir / name
                tmp = target.with_name(target.name + ".restore.tmp")
                tmp.write_bytes(source.read())
                if name == "radar.db":
                    for suffix in ("-wal", "-shm"):
                        side = data_dir / ("radar.db" + suffix)
                        try:
                            side.unlink()
                        except OSError:
                            pass
                os.replace(tmp, target)
                if name == "radar.db":
                    restored_db = True
    except Exception as error:  # noqa: BLE001
        log.warning("backup: restore failed: %s", error)
        return False
    if restored_db:
        log.info("backup: restored snapshot from GitHub (%s bytes)", len(blob))
    return restored_db


def restore_if_configured(data_dir: Path) -> bool:
    cfg = backup_config()
    if cfg is None:
        return False
    log.info("backup: checking GitHub snapshot in %s@%s", cfg["repo"], cfg["branch"])
    blob = _download_snapshot(cfg)
    if blob is None:
        log.info("backup: no remote snapshot yet")
        return False
    return _extract_snapshot(blob, data_dir)


def _make_db_snapshot(db_path: Path) -> bytes | None:
    if not db_path.is_file():
        return None
    tmp_handle = tempfile.NamedTemporaryFile(prefix="radar-backup-", suffix=".db", delete=False)
    tmp_name = tmp_handle.name
    tmp_handle.close()
    source = None
    destination = None
    try:
        source = sqlite3.connect(str(db_path), timeout=20)
        destination = sqlite3.connect(tmp_name)
        source.backup(destination)
        destination.commit()
        destination.close()
        destination = None
        source.close()
        source = None
        return Path(tmp_name).read_bytes()
    except Exception as error:  # noqa: BLE001
        log.warning("backup: sqlite snapshot failed: %s", error)
        return None
    finally:
        try:
            if destination is not None:
                destination.close()
            if source is not None:
                source.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            Path(tmp_name).unlink()
        except OSError:
            pass


def _make_snapshot(data_dir: Path) -> bytes | None:
    db_bytes = _make_db_snapshot(data_dir / "radar.db")
    if db_bytes is None:
        return None
    state_path = data_dir / "browser-state.json"
    state_bytes: bytes | None = None
    try:
        if state_path.is_file() and state_path.stat().st_size < 20_000_000:
            state_bytes = state_path.read_bytes()
    except OSError:
        state_bytes = None

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as archive:
        for name, content in (
            ("radar.db", db_bytes),
            ("browser-state.json", state_bytes),
        ):
            if content is None:
                continue
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mode = 0o600
            info.mtime = 0
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _upload_snapshot(cfg: dict[str, Any], blob: bytes) -> bool:
    url = _contents_url(cfg["repo"])
    status, body = _request(url + "?" + urllib.parse.urlencode({"ref": cfg["branch"]}), cfg["token"])
    sha: str | None = None
    if status == 200:
        try:
            sha = json.loads(body).get("sha")
        except Exception:  # noqa: BLE001
            sha = None
    elif status not in (404,):
        log.warning("backup: upload pre-check failed HTTP %s", status)
        return False

    for attempt in range(2):
        payload: dict[str, Any] = {
            "message": "backup: update xianyu-radar snapshot",
            "content": base64.b64encode(blob).decode("ascii"),
            "branch": cfg["branch"],
        }
        if sha:
            payload["sha"] = sha
        status, body = _request(url, cfg["token"], method="PUT", payload=payload)
        if status in (200, 201):
            log.info("backup: uploaded snapshot (%s bytes)", len(blob))
            return True
        if status == 409 and attempt == 0:
            status2, body2 = _request(
                url + "?" + urllib.parse.urlencode({"ref": cfg["branch"]}), cfg["token"]
            )
            if status2 == 200:
                try:
                    sha = json.loads(body2).get("sha")
                    continue
                except Exception:  # noqa: BLE001
                    pass
        log.warning("backup: upload failed HTTP %s: %s", status, body[:200])
        return False
    return False


class BackupWorker(threading.Thread):
    def __init__(self, data_dir: Path, cfg: dict[str, Any]):
        super().__init__(name="radar-gitbackup", daemon=True)
        self.data_dir = data_dir
        self.cfg = cfg
        self._stop = threading.Event()
        self._last_digest: str | None = None
        self._last_state_digest: str | None = None
        self._last_upload = 0.0
        self._last_attempt = 0.0

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        log.info(
            "backup: worker started for %s@%s (interval %ss)",
            self.cfg["repo"],
            self.cfg["branch"],
            self.cfg["interval"],
        )
        while not self._stop.wait(12):
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                log.warning("backup: worker tick failed", exc_info=True)
        # One last best-effort snapshot on graceful shutdown.
        try:
            self._tick(force=True)
        except Exception:  # noqa: BLE001
            pass

    def _state_digest(self) -> str | None:
        path = self.data_dir / "browser-state.json"
        try:
            if path.is_file():
                return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            pass
        return None

    def _tick(self, force: bool = False) -> None:
        state_digest = self._state_digest()
        snapshot = _make_snapshot(self.data_dir)
        if snapshot is None:
            return
        digest = hashlib.sha256(snapshot).hexdigest()
        now = time.time()
        if digest == self._last_digest and not force:
            self._last_state_digest = state_digest
            return
        state_changed = (
            self._last_digest is not None and state_digest != self._last_state_digest
        )
        due = now - self._last_upload >= self.cfg["interval"]
        first_attempt = self._last_attempt == 0.0
        if not force and not first_attempt and not state_changed and not due:
            return
        self._last_attempt = now
        self._last_upload = now
        if _upload_snapshot(self.cfg, snapshot):
            self._last_digest = digest
            self._last_state_digest = state_digest


def start_backup_worker(data_dir: Path) -> BackupWorker | None:
    cfg = backup_config()
    if cfg is None:
        return None
    worker = BackupWorker(data_dir, cfg)
    worker.start()
    return worker
