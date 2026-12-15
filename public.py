#!/usr/bin/env python3
"""临时公网入口：用 Tunnelmole 的免费 HTTPS 隧道把 127.0.0.1:8787 开出去。

这个地址适合临时给家人朋友使用；重启/断线会换域名，也不保证长期在线。
要长期稳定、且不依赖这台 Mac，请使用 DEPLOY.md 的 Linux 服务器部署方案。
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
TUNNELMOLE_URL_RE = re.compile(r"https://[a-z0-9-]+\.tunnelmole\.net")


def is_our_server_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/health", timeout=1.5
        ) as response:
            info = json.loads(response.read(2000).decode("utf-8"))
        return isinstance(info, dict) and info.get("app") == "xianyu-radar"
    except Exception:  # noqa: BLE001
        return False


def ensure_server(port: int) -> subprocess.Popen[bytes] | None:
    if is_our_server_up(port):
        print(f"本地服务已在运行：http://127.0.0.1:{port}")
        return None
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "public-server.log"
    log_file = open(log_path, "ab")
    print(f"本地服务没在运行，先启动 app.py（日志：{log_path}）…")
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "app.py"), "--port", str(port), "--no-open"],
        cwd=str(ROOT),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    log_file.close()
    for _ in range(80):
        if is_our_server_up(port):
            print(f"本地服务已启动：http://127.0.0.1:{port}")
            return process
        if process.poll() is not None:
            print(f"本地服务启动失败，请看 {log_path}。")
            return process
        time.sleep(0.5)
    print("等待本地服务启动超时。")
    return process


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text).replace("\r", "")


def find_node() -> str | None:
    candidates: list[str] = []
    which = shutil.which("node")
    if which:
        candidates.append(which)
    candidates += [
        str(
            Path.home()
            / ".dsh/dsh-runtimes/dsh-primary-runtime/dependencies/node/bin/node"
        ),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        str(Path.home() / ".volta/bin/node"),
    ]
    candidates += sorted(glob.glob(str(Path.home() / ".nvm/versions/node/*/bin/node")))
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_tunnelmole_entry() -> str | None:
    """Find the tunnelmole cli already installed by `pnpm dlx tunnelmole`."""
    candidates = [ROOT / "node_modules/tunnelmole/dist/bin/tunnelmole.js"]
    home = Path.home()
    for store in (
        list((home / "Library/pnpm/store").glob("v*"))
        + list((home / ".local/share/pnpm/store").glob("v*"))
    ):
        candidates += list(
            store.glob(
                "links/@/tunnelmole/*/*/node_modules/tunnelmole/dist/bin/tunnelmole.js"
            )
        )
    candidates += list(
        home.glob(
            "Library/pnpm/global/*/node_modules/tunnelmole/dist/bin/tunnelmole.js"
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def tunnelmole_command(node: str, port: int) -> list[str]:
    entry = find_tunnelmole_entry()
    if entry:
        return [node, entry, str(port)]
    # 首次没装过 tunnelmole：如果这台机器有 pnpm，用 pnpm dlx 临时拉一次。
    pnpm_candidates = [
        Path.home()
        / ".dsh/dsh-runtimes/dsh-primary-runtime/dependencies/pnpm/bin/pnpm.mjs",
        Path.home() / "Library/pnpm/pnpm.mjs",
    ]
    which = shutil.which("pnpm")
    if which:
        pnpm_candidates.insert(0, Path(which))
    for candidate in pnpm_candidates:
        if candidate.is_file():
            return [node, str(candidate), "dlx", "tunnelmole", str(port)]
    raise RuntimeError(
        "找不到 Tunnelmole。请先在终端执行：pnpm dlx tunnelmole --help "
        "（需要 Node.js 16+），然后再运行 ./start-public.sh。"
    )


def terminate_group(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            process.kill()


def run_tunnel(port: int, url_file: Path, log_path: Path) -> None:
    node = find_node()
    if node is None:
        print("找不到 Node.js。Tunnelmole 需要 Node.js 16+；请先安装 Node.js，")
        print("或者按 DEPLOY.md 把站点部署到服务器。")
        time.sleep(8)
        return
    try:
        command = tunnelmole_command(node, port)
    except RuntimeError as error:
        print(str(error))
        time.sleep(8)
        return

    print("正在连接 Tunnelmole 的临时 HTTPS 隧道…")
    print("（免费地址是临时的：重启或掉线会换域名；要固定域名请看 DEPLOY.md）")
    env = os.environ.copy()
    env["PATH"] = str(Path(node).parent) + os.pathsep + env.get("PATH", "")
    with open(log_path, "a", encoding="utf-8", errors="replace") as log:
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
            env=env,
            start_new_session=True,
        )
        found = False
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                line = strip_ansi(raw).rstrip("\n")
                log.write(line + "\n")
                log.flush()
                if not found:
                    match = TUNNELMOLE_URL_RE.search(line)
                    if match:
                        found = True
                        url = match.group(0)
                        url_file.write_text(url + "\n", encoding="utf-8")
                        print("\n" + "=" * 62)
                        print(f"  公网地址：{url}")
                        print("  把这个地址和成员账号发给家人朋友；第一次登录后")
                        print("  就能看到同一份监控看板。")
                        print("  这个终端请保持开着：关掉它，公网地址就失效。")
                        print("=" * 62 + "\n")
                if "Error" in line or "error" in line.lower():
                    print(line[:240])
        finally:
            terminate_group(process)
            if found:
                try:
                    url_file.unlink()
                except OSError:
                    pass


def main() -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="闲鱼上新雷达 · 临时公网入口")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()
    port = args.port
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    url_file = data_dir / "public-url.txt"
    log_path = data_dir / "public-tunnel.log"

    child_server = ensure_server(port)
    if child_server is not None and child_server.poll() is not None and not is_our_server_up(port):
        return 1

    def handle_signal(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, handle_signal)
    try:
        while True:
            run_tunnel(port, url_file, log_path)
            if not is_our_server_up(port):
                break
            print("隧道中断了，5 秒后重连（新地址会刷新到这个终端）…")
            time.sleep(5)
    except KeyboardInterrupt:
        print("\n正在关闭公网隧道…")
    finally:
        try:
            url_file.unlink()
        except OSError:
            pass
        if child_server is not None and child_server.poll() is None:
            child_server.terminate()
            try:
                child_server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child_server.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
