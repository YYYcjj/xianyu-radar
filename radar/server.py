"""Tiny stdlib HTTP server and JSON API for the local radar UI."""

from __future__ import annotations

import csv
import hmac
import io
import json
import logging
import math
import os
import re
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .auth import (
    SESSION_DAYS,
    AuthError,
    clean_invite_code,
    clean_username,
    hash_password,
    normalize_username,
    validate_password,
    validate_username,
    verify_password,
)
from .db import VALID_HIT_STATUSES, Database, now_iso
from .engine import RadarEngine
from .matching import estimate_spread, split_terms
from .nlp import parse_requirement
from .notify import send_test_notification


log = logging.getLogger("radar.server")

WEB_DIR = Path(__file__).parent / "web"
SESSION_COOKIE = "xr_session"
SETTING_KEYS = (
    "poll_interval",
    "monitor_enabled",
    "notify_macos",
    "bark_url",
    "feishu_webhook",
    "wecom_webhook",
)


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class LoginThrottle:
    """Small in-memory attempt limiter for password / invite guessing."""

    def __init__(self, limit: int = 10, window_seconds: int = 600):
        self.limit = limit
        self.window = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [ts for ts in self._failures.get(key, []) if now - ts < self.window]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def blocked_for(self, key: str) -> int:
        with self._lock:
            now = time.time()
            recent = self._recent(key, now)
            if len(recent) < self.limit:
                return 0
            return max(1, int(self.window - (now - recent[0])))

    def fail(self, key: str) -> None:
        with self._lock:
            now = time.time()
            recent = self._recent(key, now)
            recent.append(now)
            self._failures[key] = recent

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(user["id"]),
        "username": user["username"],
        "is_admin": bool(user.get("is_admin")),
    }


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _number_or_none(value: Any, label: str) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ApiError(f"{label}需要是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ApiError(f"{label}需要是数字") from error
    if not math.isfinite(number) or number < 0:
        raise ApiError(f"{label}不能小于 0")
    return number


def normalize_task_payload(
    payload: dict[str, Any], *, creating: bool, existing: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError("请求内容格式不对")
    data: dict[str, Any] = {}

    def has(key: str) -> bool:
        return key in payload

    if has("keyword") or creating:
        keyword = re.sub(r"\s+", " ", str(payload.get("keyword") or "")).strip()
        if not keyword:
            raise ApiError("请填写搜索关键词")
        if len(keyword) > 120:
            raise ApiError("关键词太长了（最多 120 个字符）")
        data["keyword"] = keyword
    if has("name"):
        data["name"] = str(payload.get("name") or "").strip()[:80]
    if has("description"):
        data["description"] = str(payload.get("description") or "").strip()[:2000]
    for field, label in (
        ("min_price", "最低价"),
        ("max_price", "最高价"),
        ("resale_price", "预计卖出价"),
        ("extra_cost", "其他成本"),
        ("min_spread", "最低净差价"),
    ):
        if has(field):
            data[field] = _number_or_none(payload.get(field), label)
    for field, label in (
        ("include_terms", "包含词"),
        ("exclude_terms", "排除词"),
        ("area_terms", "地区"),
    ):
        if has(field):
            raw = payload.get(field)
            if raw is not None and not isinstance(raw, (str, list, tuple)):
                raise ApiError(f"{label}格式不对")
            terms = split_terms(raw)
            if len(terms) > 30:
                raise ApiError(f"{label}最多 30 个")
            data[field] = terms
    for field in ("require_free_shipping", "enabled"):
        if has(field):
            data[field] = _bool(payload.get(field))

    merged = dict(existing or {})
    merged.update(data)
    if "require_free_shipping" in data and data["require_free_shipping"]:
        # no-op: kept separate from text terms on purpose
        pass
    min_price = merged.get("min_price")
    max_price = merged.get("max_price")
    if min_price is not None and max_price is not None and float(min_price) > float(max_price):
        raise ApiError("最低价不能高于最高价")
    if merged.get("min_spread") is not None and merged.get("resale_price") is None:
        raise ApiError("填写最低净差价前，请先填写预计卖出价")
    if creating:
        data.setdefault("description", "")
        data.setdefault("include_terms", [])
        data.setdefault("exclude_terms", [])
        data.setdefault("area_terms", [])
        data.setdefault("require_free_shipping", False)
        data.setdefault("resale_price", None)
        data.setdefault("extra_cost", 0)
        data.setdefault("min_spread", None)
        data.setdefault("enabled", True)
        if not data.get("name"):
            data["name"] = data["keyword"][:40]
    return data


def normalize_settings_payload(payload: dict[str, Any]) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ApiError("请求内容格式不对")
    values: dict[str, str] = {}
    for key in SETTING_KEYS:
        if key not in payload:
            continue
        raw = payload[key]
        if key == "poll_interval":
            try:
                value = int(raw)
            except (TypeError, ValueError) as error:
                raise ApiError("检查间隔需要是整数秒") from error
            if value < 30 or value > 7200:
                raise ApiError("检查间隔要在 30 秒到 2 小时之间")
            values[key] = str(value)
        elif key in ("monitor_enabled", "notify_macos"):
            values[key] = "1" if _bool(raw) else "0"
        else:
            text = str(raw or "").strip()
            if text:
                if len(text) > 500:
                    raise ApiError("Webhook 地址太长了")
                if not re.match(r"^https?://[^\s]+$", text):
                    raise ApiError(f"{key} 需要以 http:// 或 https:// 开头")
            values[key] = text
    return values


def _csv_safe(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


class RadarHandler(BaseHTTPRequestHandler):
    server_version = "XianyuRadar/" + __version__
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- basics

    @property
    def app(self) -> "RadarServer":
        return self.server  # type: ignore[return-value]

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(
        self, data: dict[str, Any], status: int = 200, extra: dict[str, str] | None = None
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", extra)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, fmt: str, *args: Any) -> None:  # quieter terminal
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 200_000:
            raise ApiError("请求内容过大", 413)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise ApiError("请求内容不是有效的 JSON") from error
        if not isinstance(data, dict):
            raise ApiError("请求内容格式不对")
        return data

    def _check_origin(self) -> None:
        origin = self.headers.get("Origin")
        if not origin:
            return
        host = self.headers.get("Host") or ""
        parsed = urlsplit(origin)
        if parsed.netloc != host:
            raise ApiError("只接受本机页面发出的请求", 403)

    def _require_json_content_type(self) -> None:
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError("请求需要 application/json", 415)

    # --------------------------------------------------------------- auth

    def _session_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_user(self) -> dict[str, Any] | None:
        token = self._session_token()
        if not token:
            return None
        try:
            return self.app.db.user_for_session(token)
        except Exception:  # noqa: BLE001
            log.warning("could not read session", exc_info=True)
            return None

    def _request_is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
        origin = self.headers.get("Origin") or ""
        return origin.startswith("https://")

    def _session_cookie(self, token: str) -> str:
        parts = [
            f"{SESSION_COOKIE}={token}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={SESSION_DAYS * 86400 if token else 0}",
        ]
        if token and self._request_is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def _login_response(self, user: dict[str, Any]) -> None:
        token = self.app.db.create_session(int(user["id"]))
        self.app.db.mark_user_login(int(user["id"]))
        log.info("user %s logged in", user.get("username"))
        self._json(
            {"ok": True, "user": public_user(user)},
            extra={"Set-Cookie": self._session_cookie(token)},
        )

    def _client_key(self, prefix: str) -> str:
        ip = (
            self.headers.get("CF-Connecting-IP")
            or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or self.client_address[0]
        )
        return f"{prefix}:{ip}"

    def _auth_status_payload(self, user: dict[str, Any] | None) -> dict[str, Any]:
        has_users = self.app.db.count_users() > 0
        return {
            "ok": True,
            "has_users": has_users,
            "authenticated": bool(user),
            "user": public_user(user) if user else None,
        }

    def _auth_me_payload(self, user: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": True, "user": public_user(user)}
        if user.get("is_admin"):
            payload["invite_code"] = self.app.db.get_setting("invite_code")
            payload["users"] = self.app.db.list_users()
        return payload

    # ------------------------------------------------------------- routes

    def do_GET(self) -> None:
        try:
            path = urlsplit(self.path).path
            user = self._current_user()
            if path == "/login":
                if user:
                    self._redirect("/")
                else:
                    self._serve_file(WEB_DIR / "login.html")
                return
            if path == "/favicon.ico":
                self._serve_file(WEB_DIR / "favicon.svg")
                return
            if path.startswith("/static/"):
                relative = path[len("/static/") :]
                candidate = (WEB_DIR / relative).resolve()
                if WEB_DIR.resolve() not in candidate.parents:
                    self._error("找不到文件", 404)
                    return
                self._serve_file(candidate)
                return
            if path == "/api/health":
                payload = {"ok": True, "app": "xianyu-radar", "version": __version__}
                try:
                    import pathlib

                    total_kb = 0
                    for entry in os.listdir("/proc"):
                        if entry.isdigit():
                            status = pathlib.Path("/proc", entry, "status").read_text(
                                errors="ignore"
                            )
                            for line in status.splitlines():
                                if line.startswith("VmRSS:"):
                                    total_kb += int(line.split()[1])
                                    break
                    payload["memory_mb"] = round(total_kb / 1024)
                except Exception:  # noqa: BLE001 - diagnostics only
                    pass
                self._json(payload)
                return
            if path == "/api/auth/status":
                self._json(self._auth_status_payload(user))
                return
            if path == "/api/auth/me":
                if not user:
                    self._error("请先登录", 401)
                    return
                self._json(self._auth_me_payload(user))
                return

            if path.startswith("/api/") and not user:
                self._error("请先登录", 401)
                return
            if not user:
                self._redirect("/login")
                return

            if path == "/" or path == "/index.html":
                self._serve_file(WEB_DIR / "index.html")
            elif path == "/api/state":
                self._json(self.app.build_state(user))
            elif path == "/api/export.csv":
                self._export_csv()
            elif path == "/api/login/screen":
                screen = self.app.engine.login_screen_path()
                if screen is None or not screen.is_file():
                    self._error("还没有可显示的登录画面", 404)
                    return
                self._serve_file(screen)
            else:
                self._error("找不到这个地址", 404)
        except ApiError as error:
            self._error(error.message, error.status)
        except Exception as error:  # noqa: BLE001
            log.error("GET %s failed: %s", self.path, error, exc_info=True)
            self._error("服务器内部错误", 500)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        self._handle_write("POST")

    def do_PUT(self) -> None:
        self._handle_write("PUT")

    def do_PATCH(self) -> None:
        self._handle_write("PATCH")

    def do_DELETE(self) -> None:
        self._handle_write("DELETE")

    def _handle_write(self, method: str) -> None:
        try:
            self._check_origin()
            path = urlsplit(self.path).path
            if method in ("POST", "PUT", "PATCH"):
                self._require_json_content_type()
                payload = self._read_json()
            elif method == "DELETE":
                # 客户端会带上一个空 JSON body；即使不用也要读掉，否则 keep-alive 会串读。
                payload = self._read_json() if int(self.headers.get("Content-Length") or 0) > 0 else {}
            else:
                payload = {}

            user = self._current_user()
            if path == "/api/auth/login" and method == "POST":
                username = clean_username(payload.get("username"))
                password = str(payload.get("password") or "")
                if not username or not password:
                    raise ApiError("请填写用户名和密码")
                throttle_key = self._client_key("login:" + normalize_username(username))
                wait = self.app.login_throttle.blocked_for(throttle_key)
                if wait:
                    raise ApiError(f"尝试次数太多，请 {wait} 秒后再试", 429)
                account = self.app.db.get_user_by_username(username)
                if account is None or not verify_password(password, account["password_hash"]):
                    self.app.login_throttle.fail(throttle_key)
                    raise ApiError("用户名或密码不对", 401)
                self.app.login_throttle.clear(throttle_key)
                self._login_response(account)
                return
            if path == "/api/auth/setup" and method == "POST":
                if self.app.db.count_users() > 0:
                    raise ApiError("站点已经初始化了，请直接登录", 409)
                try:
                    username = validate_username(payload.get("username"))
                    password = validate_password(payload.get("password"))
                except AuthError as error:
                    raise ApiError(str(error)) from error
                user = self.app.db.create_user(
                    username, hash_password(password), is_admin=True
                )
                log.info("first admin created: %s", username)
                self.app.engine.add_activity(f"创建管理员账号「{username}」", "info")
                self._login_response(user)
                return
            if path == "/api/auth/register" and method == "POST":
                if self.app.db.count_users() == 0:
                    raise ApiError("请先创建管理员账号", 409)
                throttle_key = self._client_key("register")
                wait = self.app.login_throttle.blocked_for(throttle_key)
                if wait:
                    raise ApiError(f"尝试次数太多，请 {wait} 秒后再试", 429)
                invite = clean_invite_code(payload.get("invite_code"))
                expected = clean_invite_code(self.app.db.get_setting("invite_code"))
                if not invite or not hmac.compare_digest(invite, expected):
                    self.app.login_throttle.fail(throttle_key)
                    raise ApiError("邀请码不对", 403)
                self.app.login_throttle.clear(throttle_key)
                try:
                    username = validate_username(payload.get("username"))
                    password = validate_password(payload.get("password"))
                except AuthError as error:
                    raise ApiError(str(error)) from error
                try:
                    user = self.app.db.create_user(
                        username, hash_password(password), is_admin=False
                    )
                except ValueError as error:
                    raise ApiError(str(error), 409) from error
                self.app.engine.add_activity(f"新成员「{username}」加入", "info")
                self._login_response(user)
                return
            if path == "/api/auth/logout" and method == "POST":
                token = self._session_token()
                if token:
                    self.app.db.delete_session(token)
                self._json(
                    {"ok": True}, extra={"Set-Cookie": self._session_cookie("")}
                )
                return

            if not user:
                raise ApiError("请先登录", 401)

            if path == "/api/auth/change-password" and method == "POST":
                old_password = str(payload.get("old_password") or "")
                try:
                    new_password = validate_password(payload.get("new_password"))
                except AuthError as error:
                    raise ApiError(str(error)) from error
                account = self.app.db.get_user_by_username(user["username"])
                if account is None or not verify_password(
                    old_password, account["password_hash"]
                ):
                    raise ApiError("当前密码不对", 400)
                self.app.db.set_user_password(
                    int(user["id"]), hash_password(new_password)
                )
                token = self._session_token() or ""
                self.app.db.delete_other_sessions(int(user["id"]), token)
                self._json({"ok": True})
                return
            if path == "/api/auth/invite/rotate" and method == "POST":
                if not user.get("is_admin"):
                    raise ApiError("只有管理员可以更换邀请码", 403)
                code = self.app.db.rotate_invite_code()
                self._json({"ok": True, "invite_code": code})
                return
            member_match = re.fullmatch(r"/api/auth/users/(\d+)", path)
            if member_match and method == "DELETE":
                if not user.get("is_admin"):
                    raise ApiError("只有管理员可以移除成员", 403)
                target_id = int(member_match.group(1))
                if target_id == int(user["id"]):
                    raise ApiError("不能移除自己")
                if not self.app.db.delete_user(target_id):
                    raise ApiError("成员不存在", 404)
                self._json({"ok": True})
                return

            if path == "/api/parse" and method == "POST":
                self._json({"ok": True, "parsed": parse_requirement(str(payload.get("text") or ""))})
                return
            if path == "/api/tasks" and method == "POST":
                data = normalize_task_payload(payload, creating=True)
                task = self.app.db.create_task(data)
                self.app.engine.add_activity(f"新建监控「{task.get('name') or task['keyword']}」", "info")
                self.app.engine.wake_up()
                self._json({"ok": True, "task": task}, 201)
                return
            if path == "/api/check_all" and method == "POST":
                self.app.engine.submit("check_all")
                self._json({"ok": True})
                return
            if path == "/api/hits/read-all" and method == "POST":
                count = self.app.db.mark_all_read()
                self._json({"ok": True, "count": count})
                return
            if path == "/api/login/open" and method == "POST":
                self.app.engine.submit("open_login")
                self._json({"ok": True})
                return
            if path == "/api/login/verify" and method == "POST":
                self.app.engine.submit("verify_login")
                self._json({"ok": True})
                return
            if path == "/api/settings" and method in ("POST", "PUT", "PATCH"):
                values = normalize_settings_payload(payload)
                self.app.db.set_settings(values)
                self.app.engine.wake_up()
                self._json({"ok": True, "settings": self.app.public_settings()})
                return
            if path == "/api/settings/test_notify" and method == "POST":
                results = send_test_notification(self.app.db.get_settings())
                self._json({"ok": True, "results": results})
                return

            match = re.fullmatch(r"/api/tasks/(\d+)/check", path)
            if match and method == "POST":
                task_id = int(match.group(1))
                if self.app.db.get_task(task_id) is None:
                    raise ApiError("这个监控条件不存在", 404)
                self.app.engine.submit("check_task", task_id=task_id)
                self._json({"ok": True})
                return

            match = re.fullmatch(r"/api/tasks/(\d+)", path)
            if match and method in ("PUT", "PATCH"):
                task_id = int(match.group(1))
                existing = self.app.db.get_task(task_id)
                if existing is None:
                    raise ApiError("这个监控条件不存在", 404)
                data = normalize_task_payload(payload, creating=False, existing=existing)
                task = self.app.db.update_task(task_id, data)
                self.app.engine.wake_up()
                self._json({"ok": True, "task": task})
                return
            if match and method == "DELETE":
                if not self.app.db.delete_task(int(match.group(1))):
                    raise ApiError("这个监控条件不存在", 404)
                self._json({"ok": True})
                return

            match = re.fullmatch(r"/api/hits/(\d+)/status", path)
            if match and method == "POST":
                status = str(payload.get("status") or "")
                if status not in VALID_HIT_STATUSES:
                    raise ApiError("不支持的状态")
                if not self.app.db.set_hit_status(int(match.group(1)), status):
                    raise ApiError("这条商品记录不存在", 404)
                self._json({"ok": True})
                return

            self._error("找不到这个地址", 404)
        except ApiError as error:
            self._error(error.message, error.status)
        except Exception as error:  # noqa: BLE001
            log.error("%s %s failed: %s", method, self.path, error, exc_info=True)
            self._error("服务器内部错误：" + str(error)[:200], 500)

    # ------------------------------------------------------------- files

    def _serve_file(self, path: Path) -> None:
        if not path.is_file():
            self._error("找不到文件", 404)
            return
        suffix = path.suffix.lower()
        types = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".json": "application/json; charset=utf-8",
        }
        self._send(200, path.read_bytes(), types.get(suffix, "application/octet-stream"))

    def _export_csv(self) -> None:
        hits = self.app.db.all_hits_for_export()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "监控任务",
                "搜索关键词",
                "商品ID",
                "标题",
                "价格",
                "预计卖出价",
                "其他成本",
                "预估净差价",
                "回报率%",
                "地区",
                "卖家",
                "标签",
                "发布时间",
                "发现时间",
                "首次建档",
                "状态",
                "链接",
            ]
        )
        for hit in hits:
            price = hit.get("price")
            spread = estimate_spread(
                {"resale_price": hit.get("task_resale_price"), "extra_cost": hit.get("task_extra_cost")},
                price,
            )
            try:
                roi = (spread / float(price) * 100) if spread is not None and float(price) > 0 else None
            except (TypeError, ValueError):
                roi = None
            writer.writerow(
                [
                    _csv_safe(hit.get("task_name") or ""),
                    _csv_safe(hit.get("task_keyword") or ""),
                    _csv_safe(hit.get("item_id") or ""),
                    _csv_safe(hit.get("title") or ""),
                    hit.get("price") if hit.get("price") is not None else "",
                    hit.get("task_resale_price") if hit.get("task_resale_price") is not None else "",
                    hit.get("task_extra_cost") if hit.get("task_extra_cost") is not None else "",
                    spread if spread is not None else "",
                    round(roi, 2) if roi is not None else "",
                    _csv_safe(hit.get("area") or ""),
                    _csv_safe(hit.get("seller") or ""),
                    _csv_safe("、".join(hit.get("tags") or [])),
                    hit.get("published_at") or "",
                    hit.get("found_at") or "",
                    "是" if hit.get("is_baseline") else "否",
                    hit.get("status") or "",
                    _csv_safe(hit.get("url") or ""),
                ]
            )
        body = "\ufeff".encode("utf-8") + buffer.getvalue().encode("utf-8")
        self._send(
            200,
            body,
            "text/csv; charset=utf-8",
            {"Content-Disposition": 'attachment; filename="xianyu-radar-hits.csv"'},
        )


class RadarServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], db: Database, engine: RadarEngine):
        super().__init__(address, RadarHandler)
        self.db = db
        self.engine = engine
        self.login_throttle = LoginThrottle()

    def public_settings(self) -> dict[str, Any]:
        raw = self.db.get_settings()
        try:
            poll_interval = int(raw.get("poll_interval", "600"))
        except ValueError:
            poll_interval = 600
        return {
            "poll_interval": poll_interval,
            "monitor_enabled": raw.get("monitor_enabled", "0") == "1",
            "notify_macos": raw.get("notify_macos", "1") == "1",
            "bark_url": raw.get("bark_url", ""),
            "feishu_webhook": raw.get("feishu_webhook", ""),
            "wecom_webhook": raw.get("wecom_webhook", ""),
        }

    def build_state(self, user: dict[str, Any] | None = None) -> dict[str, Any]:
        tasks = self.db.list_tasks()
        hits = self.db.list_hits(300)
        stats = self.db.stats()
        stats["tasks_total"] = len(tasks)
        stats["tasks_enabled"] = sum(1 for task in tasks if task["enabled"])
        state = {
            "ok": True,
            "now": now_iso(),
            "version": __version__,
            "engine": self.engine.snapshot(),
            "settings": self.public_settings(),
            "tasks": tasks,
            "hits": hits,
            "stats": stats,
        }
        if user:
            state["user"] = public_user(user)
            if user.get("is_admin"):
                state["admin"] = {
                    "invite_code": self.db.get_setting("invite_code"),
                    "users": self.db.list_users(),
                }
        return state


def build_server(
    *, host: str, port: int, db: Database, engine: RadarEngine
) -> RadarServer:
    return RadarServer((host, port), db, engine)
