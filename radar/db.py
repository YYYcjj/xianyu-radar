"""SQLite storage for 闲鱼上新雷达."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .auth import new_invite_code, new_session_token, normalize_username, token_hash


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    keyword TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    min_price REAL,
    max_price REAL,
    include_terms TEXT NOT NULL DEFAULT '[]',
    exclude_terms TEXT NOT NULL DEFAULT '[]',
    area_terms TEXT NOT NULL DEFAULT '[]',
    require_free_shipping INTEGER NOT NULL DEFAULT 0,
    resale_price REAL,
    extra_cost REAL NOT NULL DEFAULT 0,
    min_spread REAL,
    enabled INTEGER NOT NULL DEFAULT 1,
    baseline_done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_checked_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_new_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL,
    area TEXT NOT NULL DEFAULT '',
    seller TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    published_at TEXT,
    found_at TEXT NOT NULL,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    notified INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'new',
    UNIQUE(task_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_hits_found_at ON hits(found_at DESC);
CREATE INDEX IF NOT EXISTS idx_hits_status ON hits(status);
CREATE INDEX IF NOT EXISTS idx_hits_task ON hits(task_id);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    username_norm TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
"""

DEFAULT_SETTINGS: dict[str, str] = {
    "poll_interval": "600",
    "monitor_enabled": "0",
    "notify_macos": "1",
    "bark_url": "",
    "feishu_webhook": "",
    "wecom_webhook": "",
    "logged_in": "0",
}

JSON_LIST_FIELDS = ("include_terms", "exclude_terms", "area_terms")
TASK_EDITABLE_FIELDS = (
    "name",
    "keyword",
    "description",
    "min_price",
    "max_price",
    "include_terms",
    "exclude_terms",
    "area_terms",
    "require_free_shipping",
    "resale_price",
    "extra_cost",
    "min_spread",
    "enabled",
)
MATCHING_FIELDS = (
    "keyword",
    "min_price",
    "max_price",
    "include_terms",
    "exclude_terms",
    "area_terms",
    "require_free_shipping",
    "resale_price",
    "extra_cost",
    "min_spread",
)
VALID_HIT_STATUSES = ("new", "seen", "starred", "hidden")


def now_iso() -> str:
    """Local time with an explicit UTC offset, e.g. 2026-12-14T23:01:02+08:00."""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def today_start_iso() -> str:
    local_now = datetime.now(timezone.utc).astimezone()
    start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat(timespec="seconds")


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for field in JSON_LIST_FIELDS:
        try:
            value = json.loads(data.get(field) or "[]")
        except (TypeError, ValueError):
            value = []
        data[field] = value if isinstance(value, list) else []
    data["require_free_shipping"] = bool(data["require_free_shipping"])
    data["enabled"] = bool(data["enabled"])
    data["baseline_done"] = bool(data["baseline_done"])
    return data


def _row_to_hit(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    try:
        value = json.loads(data.get("tags") or "[]")
    except (TypeError, ValueError):
        value = []
    data["tags"] = value if isinstance(value, list) else []
    data["is_baseline"] = bool(data["is_baseline"])
    data["notified"] = bool(data["notified"])
    return data


def _encode_task_fields(fields: dict[str, Any]) -> dict[str, Any]:
    encoded: dict[str, Any] = {}
    for key, value in fields.items():
        if key in JSON_LIST_FIELDS and not isinstance(value, str):
            encoded[key] = json.dumps(value, ensure_ascii=False)
        elif isinstance(value, bool):
            encoded[key] = 1 if value else 0
        else:
            encoded[key] = value
    return encoded


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init(self) -> None:
        with self.conn() as conn:
            conn.executescript(SCHEMA)
            task_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            for name, definition in {
                "resale_price": "REAL",
                "extra_cost": "REAL NOT NULL DEFAULT 0",
                "min_spread": "REAL",
            }.items():
                if name not in task_columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                    (key, value),
                )
            row = conn.execute(
                "SELECT value FROM settings WHERE key = 'invite_code'"
            ).fetchone()
            if row is None or not row["value"]:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES ('invite_code', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (new_invite_code(),),
                )

    # ------------------------------------------------------------------ tasks

    def list_tasks(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
        return [_row_to_task(row) for row in rows]

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self.conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(row) if row else None

    def create_task(self, data: dict[str, Any]) -> dict[str, Any]:
        stamp = now_iso()
        values: dict[str, Any] = {
            "name": data.get("name") or data.get("keyword", ""),
            "keyword": data["keyword"],
            "description": data.get("description", ""),
            "min_price": data.get("min_price"),
            "max_price": data.get("max_price"),
            "include_terms": data.get("include_terms", []),
            "exclude_terms": data.get("exclude_terms", []),
            "area_terms": data.get("area_terms", []),
            "require_free_shipping": bool(data.get("require_free_shipping", False)),
            "resale_price": data.get("resale_price"),
            "extra_cost": 0 if data.get("extra_cost") is None else data.get("extra_cost"),
            "min_spread": data.get("min_spread"),
            "enabled": bool(data.get("enabled", True)),
            "baseline_done": 0,
            "created_at": stamp,
            "updated_at": stamp,
        }
        encoded = _encode_task_fields(values)
        columns = ", ".join(encoded)
        placeholders = ", ".join("?" for _ in encoded)
        with self.conn() as conn:
            cursor = conn.execute(
                f"INSERT INTO tasks ({columns}) VALUES ({placeholders})",
                list(encoded.values()),
            )
            task_id = int(cursor.lastrowid)
        task = self.get_task(task_id)
        assert task is not None
        return task

    def update_task(self, task_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        with self.conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            old = _row_to_task(row)
            changed = {
                key: value for key, value in fields.items() if key in TASK_EDITABLE_FIELDS
            }
            if not changed:
                return old
            matching_changed = any(
                key in changed and changed[key] != old.get(key) for key in MATCHING_FIELDS
            )
            if matching_changed:
                # 条件变了：下一轮以当前结果重新建档，避免把大量旧商品当成新提醒。
                changed["baseline_done"] = 0
                changed["last_checked_at"] = None
                changed["last_status"] = None
                changed["last_error"] = None
                changed["last_new_count"] = 0
            changed["updated_at"] = now_iso()
            encoded = _encode_task_fields(changed)
            assignments = ", ".join(f"{key} = ?" for key in encoded)
            conn.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                [*encoded.values(), task_id],
            )
        return self.get_task(task_id)

    def delete_task(self, task_id: int) -> bool:
        with self.conn() as conn:
            cursor = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            return cursor.rowcount > 0

    def record_task_check(
        self,
        task_id: int,
        *,
        checked_at: str,
        status: str,
        error: str | None = None,
        new_count: int = 0,
        baseline_done: bool | None = None,
    ) -> None:
        sets = [
            "last_checked_at = ?",
            "last_status = ?",
            "last_error = ?",
            "last_new_count = ?",
        ]
        params: list[Any] = [checked_at, status, error, int(new_count)]
        if baseline_done is not None:
            sets.append("baseline_done = ?")
            params.append(1 if baseline_done else 0)
        params.append(task_id)
        with self.conn() as conn:
            conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", params)

    # ------------------------------------------------------------------- hits

    def add_hit(
        self,
        task_id: int,
        item: dict[str, Any],
        *,
        is_baseline: bool,
        found_at: str | None = None,
    ) -> tuple[int, bool]:
        """Insert a hit, or refresh it if already present.

        Returns (hit id, was_new).
        """
        with self.conn() as conn:
            existing = conn.execute(
                "SELECT id FROM hits WHERE task_id = ? AND item_id = ?",
                (task_id, item["item_id"]),
            ).fetchone()
            if existing is not None:
                conn.execute(
                    """UPDATE hits SET title = ?, price = ?, area = ?, seller = ?,
                           url = ?, image_url = ?, tags = ?, published_at = ?
                       WHERE id = ?""",
                    (
                        item["title"],
                        item.get("price"),
                        item.get("area", ""),
                        item.get("seller", ""),
                        item.get("url", ""),
                        item.get("image_url", ""),
                        json.dumps(item.get("tags", []), ensure_ascii=False),
                        item.get("published_at"),
                        existing["id"],
                    ),
                )
                return int(existing["id"]), False
            cursor = conn.execute(
                """INSERT INTO hits(
                       task_id, item_id, title, price, area, seller, url, image_url,
                       tags, published_at, found_at, is_baseline, status
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')""",
                (
                    task_id,
                    item["item_id"],
                    item["title"],
                    item.get("price"),
                    item.get("area", ""),
                    item.get("seller", ""),
                    item.get("url", ""),
                    item.get("image_url", ""),
                    json.dumps(item.get("tags", []), ensure_ascii=False),
                    item.get("published_at"),
                    found_at or now_iso(),
                    1 if is_baseline else 0,
                ),
            )
            return int(cursor.lastrowid), True

    def set_hit_notified(self, hit_id: int) -> None:
        with self.conn() as conn:
            conn.execute("UPDATE hits SET notified = 1 WHERE id = ?", (hit_id,))

    def set_hit_status(self, hit_id: int, status: str) -> bool:
        if status not in VALID_HIT_STATUSES:
            return False
        with self.conn() as conn:
            cursor = conn.execute(
                "UPDATE hits SET status = ? WHERE id = ?", (status, hit_id)
            )
            return cursor.rowcount > 0

    def mark_all_read(self) -> int:
        with self.conn() as conn:
            cursor = conn.execute(
                "UPDATE hits SET status = 'seen' WHERE status = 'new'"
            )
            return cursor.rowcount

    def list_hits(self, limit: int = 300) -> list[dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute(
                """SELECT h.*, t.name AS task_name, t.keyword AS task_keyword,
                          t.resale_price AS task_resale_price,
                          t.extra_cost AS task_extra_cost,
                          t.min_spread AS task_min_spread
                   FROM hits h JOIN tasks t ON t.id = h.task_id
                   WHERE h.status != 'hidden'
                   ORDER BY h.found_at DESC, h.id DESC LIMIT ?""",
                (max(1, int(limit)),),
            ).fetchall()
        return [_row_to_hit(row) for row in rows]

    def all_hits_for_export(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute(
                """SELECT h.*, t.name AS task_name, t.keyword AS task_keyword,
                          t.resale_price AS task_resale_price,
                          t.extra_cost AS task_extra_cost,
                          t.min_spread AS task_min_spread
                   FROM hits h JOIN tasks t ON t.id = h.task_id
                   WHERE h.status != 'hidden'
                   ORDER BY h.found_at DESC, h.id DESC"""
            ).fetchall()
        return [_row_to_hit(row) for row in rows]

    def stats(self) -> dict[str, int]:
        today = today_start_iso()
        with self.conn() as conn:
            new_count = conn.execute(
                """SELECT COUNT(*) AS n FROM hits
                   WHERE status = 'new' AND is_baseline = 0 AND status != 'hidden'"""
            ).fetchone()["n"]
            starred = conn.execute(
                "SELECT COUNT(*) AS n FROM hits WHERE status = 'starred'"
            ).fetchone()["n"]
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM hits WHERE status != 'hidden'"
            ).fetchone()["n"]
            today_new = conn.execute(
                """SELECT COUNT(*) AS n FROM hits
                   WHERE found_at >= ? AND is_baseline = 0 AND status != 'hidden'""",
                (today,),
            ).fetchone()["n"]
        return {
            "new": int(new_count),
            "starred": int(starred),
            "total": int(total),
            "today_new": int(today_new),
        }

    # ------------------------------------------------------------------ users

    @staticmethod
    def _user_dict(row: sqlite3.Row, *, with_hash: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": int(row["id"]),
            "username": row["username"],
            "is_admin": bool(row["is_admin"]),
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
        }
        if with_hash:
            data["password_hash"] = row["password_hash"]
        return data

    def count_users(self) -> int:
        with self.conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"])

    def create_user(
        self, username: str, password_hash: str, *, is_admin: bool = False
    ) -> dict[str, Any]:
        stamp = now_iso()
        try:
            with self.conn() as conn:
                cursor = conn.execute(
                    """INSERT INTO users(username, username_norm, password_hash, is_admin, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        username,
                        normalize_username(username),
                        password_hash,
                        1 if is_admin else 0,
                        stamp,
                    ),
                )
                user_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as error:
            raise ValueError("用户名已被使用") from error
        user = self.get_user(user_id)
        assert user is not None
        return user

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self.conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._user_dict(row) if row else None

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self.conn() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username_norm = ?",
                (normalize_username(username),),
            ).fetchone()
        return self._user_dict(row, with_hash=True) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self.conn() as conn:
            rows = conn.execute(
                "SELECT id, username, is_admin, created_at, last_login_at "
                "FROM users ORDER BY id"
            ).fetchall()
        return [self._user_dict(row) for row in rows]

    def set_user_password(self, user_id: int, password_hash: str) -> bool:
        with self.conn() as conn:
            cursor = conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (password_hash, user_id),
            )
            return cursor.rowcount > 0

    def mark_user_login(self, user_id: int) -> None:
        with self.conn() as conn:
            conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?",
                (now_iso(), user_id),
            )

    def delete_user(self, user_id: int) -> bool:
        with self.conn() as conn:
            cursor = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return cursor.rowcount > 0

    # --------------------------------------------------------------- sessions

    def create_session(self, user_id: int, days: int = 30) -> str:
        token = new_session_token()
        now = int(time.time())
        with self.conn() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE expires_at <= ?", (now,)
            )
            conn.execute(
                """INSERT INTO sessions(token_hash, user_id, created_at, expires_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    token_hash(token),
                    user_id,
                    now_iso(),
                    now + days * 86400,
                    now,
                ),
            )
        return token

    def user_for_session(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        hashed = token_hash(token)
        now = int(time.time())
        with self.conn() as conn:
            row = conn.execute(
                """SELECT u.id, u.username, u.is_admin, u.created_at, u.last_login_at
                   FROM sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = ? AND s.expires_at > ?""",
                (hashed, now),
            ).fetchone()
            if row is None:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hashed,))
                return None
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (now, hashed),
            )
        return self._user_dict(row)

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self.conn() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),)
            )

    def delete_other_sessions(self, user_id: int, keep_token: str) -> None:
        with self.conn() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
                (user_id, token_hash(keep_token)),
            )

    def delete_user_sessions(self, user_id: int) -> None:
        with self.conn() as conn:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def rotate_invite_code(self) -> str:
        code = new_invite_code()
        self.set_setting("invite_code", code)
        return code

    # --------------------------------------------------------------- settings

    def get_settings(self) -> dict[str, str]:
        with self.conn() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set_settings(self, values: dict[str, str]) -> dict[str, str]:
        with self.conn() as conn:
            for key, value in values.items():
                conn.execute(
                    """INSERT INTO settings(key, value) VALUES (?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                    (key, str(value)),
                )
        return self.get_settings()

    def get_setting(self, key: str, default: str = "") -> str:
        with self.conn() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.set_settings({key: value})
