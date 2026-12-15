"""Browser-backed polling engine.

All Playwright calls stay on one worker thread. The HTTP server talks to it
through a tiny command queue and reads a lock-protected snapshot of its state.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import queue
import random
import threading
import time
import traceback
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from .db import Database, now_iso
from .matching import match_item, parse_search_payload
from .notify import notify_hits


log = logging.getLogger("radar.engine")

SEARCH_URL = "https://www.goofish.com/search"
GOOFISH_HOME = "https://www.goofish.com/"
# 必须匹配精确的接口路径；同名前缀还有 .shade / .item.search.activate 等响应。
SEARCH_API_PATH = "/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"


class SearchError(Exception):
    """A normal search failure that should be retried later."""


class LoginRequiredError(SearchError):
    pass


class RiskControlError(SearchError):
    pass


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


class RadarEngine(threading.Thread):
    def __init__(self, db: Database, data_dir: Path):
        super().__init__(name="radar-engine", daemon=True)
        self.db = db
        self.data_dir = Path(data_dir)
        self.debug_dir = self.data_dir / "debug"
        self.profile_dir = self.data_dir / "browser-profile"
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.login_screen_file = self.debug_dir / "login-screen.png"
        self.browser_state_file = self.data_dir / "browser-state.json"
        self._last_login_screen_at = 0.0

        self._commands: queue.Queue[dict[str, Any]] = queue.Queue()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._force_check: set[int] = set()
        self._force_all = False

        self._pw = None
        self._ctx = None
        self._page = None
        self._login_page = None
        self.recycle_browser = os.environ.get("XR_RECYCLE_BROWSER", "0") == "1"
        self._browser_opened_at = 0.0
        self._quiet_until = 0.0
        try:
            self.search_min_gap = max(0, int(os.environ.get("XR_MIN_SEARCH_GAP_SECONDS", "300")))
        except ValueError:
            self.search_min_gap = 300
        try:
            self.poll_jitter = max(0.0, float(os.environ.get("XR_POLL_JITTER_SECONDS", "60")))
        except ValueError:
            self.poll_jitter = 60.0
        try:
            self.daily_search_limit = max(1, int(os.environ.get("XR_DAILY_SEARCH_LIMIT", "30")))
        except ValueError:
            self.daily_search_limit = 30
        self._search_day = self.db.get_setting("search_day", "")
        try:
            self._search_count_today = int(self.db.get_setting("search_count_today", "0") or 0)
        except ValueError:
            self._search_count_today = 0
        try:
            self._last_search_epoch = float(self.db.get_setting("last_search_epoch", "0") or 0)
        except ValueError:
            self._last_search_epoch = 0.0
        self._budget_notice_day = ""

        logged_in = self.db.get_setting("logged_in", "0") == "1"
        self._state: dict[str, Any] = {
            "browser": "stopped",
            "logged_in": logged_in,
            "busy": False,
            "current_task": "",
            "message": "还没打开监控浏览器" if not logged_in else "准备打开监控浏览器…",
            "login_window_open": False,
            "activity": [],
            "last_poll_at": None,
            "last_notify_error": "",
            "login_screen_at": None,
            "cloud_recycle": self.recycle_browser,
        }

    # ------------------------------------------------------------- public API

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            data = copy.deepcopy(self._state)
        settings = self.db.get_settings()
        tasks = self.db.list_tasks()
        data["monitoring"] = (
            settings.get("monitor_enabled", "0") == "1"
            and data.get("logged_in")
            and data.get("browser") == "running"
        )
        data["automatic_enabled"] = settings.get("monitor_enabled", "0") == "1"
        data["poll_jitter_seconds"] = self.poll_jitter
        today = datetime.now().date().isoformat()
        count_today = self._search_count_today if self._search_day == today else 0
        data["search_budget"] = {
            "day": today,
            "count_today": count_today,
            "daily_limit": self.daily_search_limit,
            "min_gap_seconds": self.search_min_gap,
            "last_search_at": (
                datetime.fromtimestamp(self._last_search_epoch).isoformat(timespec="seconds")
                if self._last_search_epoch
                else None
            ),
        }
        return data

    def submit(self, command: str, **payload: Any) -> None:
        self._commands.put({"command": command, **payload})
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def login_screen_path(self) -> Path:
        return self.login_screen_file

    def wake_up(self) -> None:
        self._wake.set()

    def add_activity(self, text: str, level: str = "info") -> None:
        entry = {"at": now_iso(), "text": text, "level": level}
        with self._lock:
            activity = self._state["activity"]
            activity.insert(0, entry)
            del activity[30:]
        log.info("[%s] %s", level, text)

    def _set_state(self, **values: Any) -> None:
        with self._lock:
            self._state.update(values)

    # ---------------------------------------------------------------- run loop

    def run(self) -> None:
        log.info("engine thread started")
        try:
            while not self._stop.is_set():
                self._drain_commands()
                if self._stop.is_set():
                    break
                try:
                    if not self.recycle_browser:
                        self._maybe_auto_start()
                    self._poll_due_tasks()
                    self._capture_login_screen_if_needed()
                    if self.recycle_browser:
                        self._maybe_release_browser()
                except Exception:  # noqa: BLE001 - keep the worker alive
                    log.error("engine loop error:\n%s", traceback.format_exc())
                    self._set_state(busy=False, current_task="", message="引擎内部出错，详情见日志")
                    self.add_activity("引擎内部出错，已写入日志 data/radar.log", "error")
                    self._stop.wait(3)
                self._wake.wait(0.5)
                self._wake.clear()
        finally:
            self._close_browser()
            log.info("engine thread stopped")

    def _drain_commands(self) -> None:
        while True:
            try:
                item = self._commands.get_nowait()
            except queue.Empty:
                break
            command = item.get("command")
            try:
                if command == "open_login":
                    self._open_login_window()
                elif command == "verify_login":
                    self._verify_login()
                elif command == "check_task":
                    try:
                        task_id = int(item.get("task_id"))
                        self._force_check.add(task_id)
                        self._set_state(message="马上检查这个监控条件…")
                    except (TypeError, ValueError):
                        pass
                elif command == "check_all":
                    self._force_all = True
                    # 排队成逐任务检查，避免一次把所有条件连续查完。
                    for task in self.db.list_tasks():
                        if task.get("enabled"):
                            self._force_check.add(int(task["id"]))
                    self._set_state(message="马上检查所有监控条件…")
                elif command == "wake":
                    pass
            except Exception:  # noqa: BLE001
                log.error("command %s failed:\n%s", command, traceback.format_exc())
                self._set_state(busy=False, current_task="", message="操作失败，详情见日志")
                self.add_activity(f"操作 {command} 失败，详情见 data/radar.log", "error")

    # --------------------------------------------------------------- browser io

    def _ensure_browser(self) -> bool:
        if self._ctx is not None:
            try:
                if self._ctx.pages:
                    if self._page is None or self._page.is_closed():
                        self._page = self._ctx.pages[0]
                    return True
            except Exception:  # noqa: BLE001
                pass
            self._ctx = None
            self._page = None
            self._login_page = None

        self._set_state(browser="starting", message="正在启动监控浏览器…")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            message = "还没有安装 Playwright，请先运行 ./start.sh 或查看 README。"
            self._set_state(browser="error", message=message)
            log.error(message)
            return False
        try:
            if self._pw is None:
                self._pw = sync_playwright().start()
            env_channel = os.environ.get("XIANYU_BROWSER_CHANNEL")
            channels: list[str | None] = [env_channel] if env_channel else ["msedge", "chrome", None]
            context = None
            last_error: Exception | None = None
            extra_browser_args = (os.environ.get("XIANYU_BROWSER_ARGS") or "").split()
            headless = (os.environ.get("XIANYU_HEADLESS") or "").strip().lower() in {
                "1", "true", "yes", "on"
            }
            user_agent = None
            if headless:
                # 无头 Chromium 的默认 UA 带 HeadlessChrome，闲鱼会返回“非法访问”。
                # 只替换 UA 成正常 Chrome 即可正常显示登录二维码。
                user_agent = (os.environ.get("XIANYU_USER_AGENT") or "").strip() or (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
                )
            for channel in channels:
                kwargs: dict[str, Any] = {
                    "headless": headless,
                    "locale": "zh-CN",
                    "timezone_id": "Asia/Shanghai",
                    "viewport": {"width": 1360, "height": 900},
                    "args": [
                        "--disable-blink-features=AutomationControlled",
                        "--disable-dev-shm-usage",
                        *extra_browser_args,
                    ],
                    "ignore_default_args": ["--enable-automation"],
                }
                if channel:
                    kwargs["channel"] = channel
                if user_agent:
                    kwargs["user_agent"] = user_agent
                try:
                    context = self._pw.chromium.launch_persistent_context(
                        str(self.profile_dir), **kwargs
                    )
                    log.info("browser launched with channel %s", channel or "chromium")
                    break
                except Exception as error:  # noqa: BLE001
                    last_error = error
                    log.warning("browser launch failed for %s: %s", channel, error)
            if context is None:
                raise RuntimeError(str(last_error) if last_error else "没有可用的浏览器")

            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            # 只在“已登录”状态下恢复 cookies。否则登录状态已失效后，旧的 unb
            # cookie 会让“验证登录”误以为还登录着，继续去请求闲鱼。
            if self._state.get("logged_in"):
                self._restore_browser_state(context)
            self._ctx = context
            pages = context.pages
            self._page = pages[0] if pages else context.new_page()
            self._page.set_default_timeout(15000)
            self._browser_opened_at = time.time()
            if self.recycle_browser:
                self._set_state(browser="running", message="云端监控浏览器已打开，正在加载闲鱼官网…")
                self.add_activity("已打开云端监控浏览器", "info")
            else:
                self._set_state(browser="running", message="监控浏览器已打开。登录后可以最小化，但不要关闭。")
                self.add_activity("已打开监控浏览器", "info")
            return True
        except Exception as error:  # noqa: BLE001
            log.error("could not start browser: %s\n%s", error, traceback.format_exc())
            self._set_state(
                browser="error",
                message="浏览器启动失败：" + str(error)[:300],
            )
            self.add_activity("浏览器启动失败，请查看 data/radar.log", "error")
            return False

    def _restore_browser_state(self, context: Any) -> None:
        """Restore cookies saved in data/browser-state.json (cloud restarts)."""
        path = self.browser_state_file
        if not path.is_file():
            return
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            cookies = state.get("cookies") or []
            if cookies:
                context.add_cookies(cookies)
                log.info("restored %s browser cookies from snapshot", len(cookies))
        except Exception as error:  # noqa: BLE001
            log.warning("could not restore browser state: %s", error)

    def _save_browser_state(self) -> None:
        """Save Playwright storage state so a restarted cloud instance stays logged in."""
        if self._ctx is None:
            return
        try:
            state = self._ctx.storage_state()
            temporary = self.browser_state_file.with_name(self.browser_state_file.name + ".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, self.browser_state_file)
        except Exception:  # noqa: BLE001
            log.warning("could not save browser state", exc_info=True)

    def _close_browser(self) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self._ctx = None
        self._page = None
        self._login_page = None
        self._pw = None
        self._browser_opened_at = 0.0
        self._set_state(browser="stopped", login_window_open=False, login_screen_at=None)

    def _maybe_release_browser(self) -> None:
        """Render free has only 512MB: release Chromium between login/check rounds.

        While we are waiting for a QR scan the browser stays up for a bounded time;
        otherwise (after a check or after a successful login) it is closed right
        away. The next due check opens it again with the saved cookies.
        """
        if self._ctx is None or self._state.get("busy"):
            return
        if self._state.get("login_window_open"):
            try:
                ttl = float(os.environ.get("XR_LOGIN_WAIT_TTL", "150"))
            except ValueError:
                ttl = 150.0
            if time.time() - self._browser_opened_at <= ttl:
                return
            self._close_browser()
            self._set_state(
                message="登录二维码等待超时，云端浏览器已关闭以节省内存。需要登录时请重新点「打开闲鱼登录窗口」。"
            )
            self.add_activity("登录二维码等待超时，已关闭云端浏览器（省内存）", "info")
            return
        log.info("cloud recycle: releasing browser after round")
        self._close_browser()

    def _reset_browser_after_crash(self, error: Exception) -> None:
        text = str(error)
        log.warning("browser session appears closed: %s", text)
        self._ctx = None
        self._page = None
        self._login_page = None
        self._set_state(
            browser="stopped",
            login_window_open=False,
            login_screen_at=None,
            busy=False,
            current_task="",
        )
        self.add_activity("监控浏览器被关闭了；恢复监控需要重新打开浏览器窗口", "warning")

    def _browser_is_alive(self) -> bool:
        if self._ctx is None:
            return False
        try:
            pages = self._ctx.pages
            return bool(pages)
        except Exception:  # noqa: BLE001
            return False

    def _has_xianyu_login_cookie(self) -> bool:
        """闲鱼的登录成功 cookie 叫 unb（登录前不会出现）。"""
        if self._ctx is None:
            return False
        try:
            return any(
                cookie.get("name") == "unb" and cookie.get("value")
                for cookie in self._ctx.cookies()
            )
        except Exception:  # noqa: BLE001
            log.warning("could not read cookies for login verification", exc_info=True)
            return False

    # ------------------------------------------------------------------ login

    def _capture_login_screen_if_needed(self) -> None:
        """Keep a recent screenshot of the login page so remote members can scan the QR."""
        if (
            self._state.get("busy")
            or self._state.get("logged_in")
            or not self._state.get("login_window_open")
        ):
            return
        page = self._login_page
        if page is None or page.is_closed():
            return
        now = time.time()
        if now - self._last_login_screen_at < 2.5:
            return
        self._last_login_screen_at = now
        try:
            # 正常的官网首页是把登录框放在 passport iframe 里，所以要到
            # frame 里找 #qrcode-img。只截二维码本身（约 190×190），放到
            # 网页里就足够大；没有看到官方登录框前不报 login_screen_at，
            # 避免用户看到骨架屏误以为“登录页没出来”。
            qr = None
            for frame in page.frames:
                try:
                    candidate = frame.locator("#qrcode-img")
                    if candidate.count() > 0:
                        qr = candidate.first
                        break
                except Exception:  # noqa: BLE001
                    continue
            if qr is not None:
                qr.screenshot(path=str(self.login_screen_file), timeout=20000)
                self._set_state(login_screen_at=now_iso())
                return
            has_login_frame = any("passport.goofish.com" in frame.url for frame in page.frames)
            if has_login_frame:
                page.screenshot(
                    path=str(self.login_screen_file), full_page=False, timeout=20000
                )
                self._set_state(login_screen_at=now_iso())
        except Exception:  # noqa: BLE001 - a screenshot failure must not stop monitoring
            log.debug("login screen screenshot failed", exc_info=True)

    def _open_login_window(self) -> None:
        if self._state.get("logged_in"):
            self._set_state(message="已经登录闲鱼了，不需要再次打开登录窗口。")
            return
        if not self._ensure_browser():
            return
        try:
            page = self._login_page
            if page is None or page.is_closed():
                page = self._ctx.new_page()
                self._login_page = page
            page.set_default_timeout(15000)
            if (
                self._page is not None
                and self._page is not page
                and not self._page.is_closed()
                and self._page.url in ("about:blank", "")
            ):
                try:
                    self._page.close()
                except Exception:  # noqa: BLE001
                    pass
                self._page = page
            page.goto(GOOFISH_HOME, wait_until="domcontentloaded", timeout=45000)
            page.bring_to_front()
            if self.recycle_browser:
                self._browser_opened_at = time.time()
            self._set_state(
                login_window_open=True,
                message=(
                    "云端浏览器已打开闲鱼官网，等下方出现二维码后扫码，并在手机上确认登录。"
                    if self.recycle_browser
                    else "请在弹出的浏览器里用闲鱼 App 扫码登录，完成后回来点「我已登录，验证一下」。"
                ),
            )
            self.add_activity("已打开闲鱼登录窗口，等待扫码", "info")
        except Exception as error:  # noqa: BLE001
            log.error("open login failed: %s", error)
            self._set_state(message="打开登录窗口失败：" + str(error)[:200])
            self.add_activity("打开登录窗口失败，请查看 data/radar.log", "error")

    def _verify_login(self) -> None:
        if not self._ensure_browser():
            return
        self._set_state(busy=True, message="正在验证登录状态…")
        try:
            page = self._page
            if page is None or page.is_closed():
                page = self._ctx.new_page()
                self._page = page
            # 扫码确认后，闲鱼会给浏览器写入登录 cookie `unb`。
            # 不要立刻发搜索请求做验证：那些请求很容易被闲鱼限流（RGV587），
            # 会把“已登录但被限流”误报成“要求登录”。
            found = self._has_xianyu_login_cookie()
            if not found:
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    time.sleep(0.7)
                    if self._has_xianyu_login_cookie():
                        found = True
                        break
            if not found:
                log.info(
                    "verify login: no unb cookie; page url=%s",
                    (page.url or "").split("?")[0],
                )
                raise LoginRequiredError(
                    "还没有检测到登录成功，请用手机闲鱼扫码并在手机上确认，稍等几秒后再试"
                )
            self.db.set_setting("logged_in", "1")
            self._save_browser_state()
            self._set_state(
                logged_in=True,
                login_window_open=(
                    False
                    if self.recycle_browser
                    else bool(self._login_page and not self._login_page.is_closed())
                ),
                busy=False,
                message="登录成功，云浏览器将按需启动检查。",
            )
            self.add_activity("登录验证成功（已检测到闲鱼登录 cookie）", "success")
            # 登录成功后不要立刻查搜索：先让页面稳定几分钟，像真人登录后
            # 而不是拿着 cookie 马上开始抓数据。
            self._quiet_until = time.time() + random.uniform(120, 240)
            self._wake.set()
        except LoginRequiredError as error:
            self.db.set_setting("logged_in", "0")
            self._set_state(
                logged_in=False,
                busy=False,
                message="还没有检测到登录成功。请用手机闲鱼扫码并在手机上确认，然后再点「我已登录，验证一下」。",
            )
            self.add_activity("登录验证未通过：" + str(error), "warning")
        except RiskControlError as error:
            self._set_state(busy=False, message="验证时遇到了闲鱼验证：" + str(error))
            self.add_activity("登录验证遇到验证码/风控提示，稍后再试", "warning")
        except Exception as error:  # noqa: BLE001
            log.error("verify login failed: %s\n%s", error, traceback.format_exc())
            self._set_state(busy=False, message="登录验证失败：" + str(error)[:200])
            self.add_activity("登录验证失败，请查看 data/radar.log", "error")
        finally:
            self._set_state(busy=False)

    # --------------------------------------------------------------- searching

    @staticmethod
    def _is_search_response(response: Any) -> bool:
        try:
            return (
                SEARCH_API_PATH in response.url
                and response.request.method == "POST"
            )
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _payload_ret(payload: dict[str, Any]) -> str:
        ret = payload.get("ret")
        if isinstance(ret, (list, tuple)):
            return " ".join(str(part) for part in ret)
        return str(ret or "")

    @staticmethod
    def _payload_mentions_login(payload: dict[str, Any]) -> bool:
        try:
            data = payload.get("data")
            text = json.dumps(data, ensure_ascii=False)[:8000]
        except Exception:  # noqa: BLE001
            text = str(payload.get("data"))[:8000]
        return (
            "passport.goofish.com" in text
            or "mini_login" in text
            or "login.taobao.com" in text
        )

    def _validate_search_payload(self, payload: Any) -> None:
        """Raise a useful error instead of treating an unauthenticated reply as success."""
        if not isinstance(payload, dict):
            raise SearchError("搜索结果格式异常")
        ret = self._payload_ret(payload)
        upper_ret = ret.upper()
        if "FAIL_SYS_USER_VALIDATE" in upper_ret or "FAIL_SYS_ILLEGAL_ACCESS" in upper_ret:
            log.warning("search API ret: %s", ret[:240])
            raise RiskControlError("闲鱼要求完成安全验证")
        if "SESSION_EXPIRED" in upper_ret or "FAIL_SYS_TOKEN" in upper_ret:
            log.warning("search API ret: %s", ret[:240])
            raise LoginRequiredError("登录状态已过期，请重新扫码登录")
        if "SUCCESS" in upper_ret:
            return
        log.warning("search API ret: %s", ret[:240])
        # RGV587_ERROR::SM::…被挤爆啦 是闲鱼的限流/风控，不是登录过期。
        # 不能把它当成 LoginRequired——否则会把已登录的 cookies 清掉。
        if "RGV587_ERROR" in upper_ret or "被挤爆" in ret:
            raise RiskControlError("闲鱼暂时限流或要求验证，请稍后再试")
        # 未登录时闲鱼也会返回 HTTP 200，data.url 会指向 passport 登录页。
        if self._payload_mentions_login(payload):
            raise LoginRequiredError("闲鱼要求登录，请重新扫码登录")
        raise SearchError("闲鱼返回失败：" + (ret[:100] or "没有 ret 字段"))

    def _save_debug_screenshot(self, page: Any, name: str = "last_search") -> None:
        try:
            path = self.debug_dir / f"{name}.png"
            page.screenshot(path=str(path), full_page=False, timeout=8000)
            log.info("saved debug screenshot: %s", path)
        except Exception:  # noqa: BLE001
            pass

    def _classify_empty_response(self, page: Any, message: str) -> SearchError:
        body = ""
        try:
            body = page.evaluate(
                "() => document.body ? document.body.innerText.slice(0, 4000) : ''"
            )
        except Exception:  # noqa: BLE001
            pass
        if any(
            marker in body
            for marker in ("登录后可以更懂你", "扫码登录", "密码登录", "请先登录", "立即登录")
        ):
            return LoginRequiredError("闲鱼要求登录，请重新扫码登录")
        try:
            if page.locator("div.baxia-dialog-mask").count() > 0:
                return RiskControlError("出现闲鱼验证弹窗")
            if page.locator("div.J_MIDDLEWARE_FRAME_WIDGET").count() > 0:
                return RiskControlError("出现闲鱼风控验证")
        except Exception:  # noqa: BLE001
            pass
        if any(word in body for word in ("滑块", "验证码", "安全验证", "验证中心")):
            return RiskControlError("页面要求完成安全验证")
        return SearchError(message)

    def _search_via_ui(self, page: Any, keyword: str) -> Any:
        """像真人一样在官网搜索框输入关键词并按回车。"""
        search_input = page.locator('input[type="text"][class*="search-input"]').first
        if search_input.count() == 0:
            page.goto(GOOFISH_HOME, wait_until="domcontentloaded", timeout=45000)
            search_input = page.locator('input[type="text"][class*="search-input"]').first
        search_input.wait_for(state="visible", timeout=30000)
        page.wait_for_timeout(random.randint(700, 1600))
        search_input.click(timeout=15000)
        search_input.fill(keyword)
        page.wait_for_timeout(random.randint(200, 600))
        with page.expect_response(self._is_search_response, timeout=30000) as info:
            search_input.press("Enter")
        return info.value

    def _search_once(self, page: Any, keyword: str) -> dict[str, Any]:
        url = SEARCH_URL + "?" + urllib.parse.urlencode({"q": keyword})
        try:
            if os.environ.get("XIANYU_SEARCH_VIA_UI", "1") != "0":
                response = self._search_via_ui(page, keyword)
            else:
                with page.expect_response(self._is_search_response, timeout=30000) as info:
                    page.goto(url, wait_until="commit", timeout=45000)
                response = info.value
        except Exception as error:  # noqa: BLE001
            message = str(error)
            if "has been closed" in message or "Target closed" in message:
                raise
            self._save_debug_screenshot(page)
            raise self._classify_empty_response(
                page,
                "30 秒内没等到搜索结果（可能登录过期、网络慢或页面改版）",
            ) from error

        try:
            payload = response.json()
        except Exception as error:  # noqa: BLE001
            raise SearchError("搜索结果不是有效的 JSON：" + str(error)[:120]) from error

        self._validate_search_payload(payload)

        # 慢一点，别让页面刚出结果就被下一条导航打断。
        try:
            page.wait_for_timeout(random.randint(500, 1100))
        except Exception:  # noqa: BLE001
            pass
        return payload

    def _maybe_auto_start(self) -> None:
        if self._ctx is not None or self._state.get("busy"):
            return
        # 启动失败后不要每 0.5 秒重试；等用户点“重试打开”再试。
        if self._state.get("browser") == "error":
            return
        settings = self.db.get_settings()
        if settings.get("monitor_enabled", "0") != "1":
            return
        if settings.get("logged_in", "0") != "1":
            return
        if not any(task["enabled"] for task in self.db.list_tasks()):
            return
        self._ensure_browser()

    def _reset_search_day_if_needed(self) -> None:
        today = datetime.now().date().isoformat()
        if today != self._search_day:
            self._search_day = today
            self._search_count_today = 0
            self.db.set_settings({"search_day": today, "search_count_today": "0"})

    def _record_search_attempt(self) -> None:
        """Every actual search attempt counts toward the global risk budget."""
        self._reset_search_day_if_needed()
        self._search_count_today += 1
        self._last_search_epoch = time.time()
        self.db.set_settings(
            {
                "search_count_today": str(self._search_count_today),
                "last_search_epoch": str(self._last_search_epoch),
            }
        )

    def _schedule_jitter(self, task_id: int, last_ts: float, interval: int) -> float:
        """Stable per-task jitter so checks do not land at exact mechanical times.

        The seed includes the last check, so the delay changes each cycle without
        adding a DB column or resampling on every 0.5-second engine loop.
        """
        if self.poll_jitter <= 0:
            return 0.0
        cap = min(self.poll_jitter, max(0.0, interval * 0.1))
        rng = random.Random(f"radar-jitter:{task_id}:{int(last_ts)}:{interval}")
        return rng.uniform(0.0, cap)

    def _due_tasks(self) -> list[dict[str, Any]]:
        now = time.time()
        if now < self._quiet_until:
            return []
        self._reset_search_day_if_needed()
        if self._search_count_today >= self.daily_search_limit:
            if self._budget_notice_day != self._search_day:
                self._budget_notice_day = self._search_day
                self._force_check.clear()
                self._force_all = False
                self._set_state(
                    message=f"今日查询已达安全上限（{self.daily_search_limit} 次），已暂停自动查询，明天会重置。"
                )
                self.add_activity("今日查询已达安全上限，已暂停自动查询", "warning")
            return []
        if self.search_min_gap and now - self._last_search_epoch < self.search_min_gap:
            return []
        settings = self.db.get_settings()
        interval = max(30, int(settings.get("poll_interval", "90") or 90))
        auto = settings.get("monitor_enabled", "0") == "1"
        tasks = self.db.list_tasks()
        selected: list[tuple[float, dict[str, Any]]] = []
        for task in tasks:
            task_id = int(task["id"])
            specific = task_id in self._force_check
            force = specific or self._force_all
            # “全部立即检查”只检查启用中的条件；单独点某个条件时允许测试已暂停的。
            if not task["enabled"] and not specific:
                continue
            if not auto and not force:
                continue
            last = _parse_iso(task.get("last_checked_at"))
            last_ts = last.timestamp() if last else 0.0
            jitter = self._schedule_jitter(task_id, last_ts, interval)
            due = (now - last_ts) >= interval + jitter
            if due or force:
                selected.append((last_ts, task))
        selected.sort(key=lambda pair: pair[0])
        return [task for _, task in selected]

    def _poll_due_tasks(self) -> None:
        if self._state.get("busy"):
            return
        if not self._state.get("logged_in"):
            self._force_check.clear()
            self._force_all = False
            return
        if self._state.get("browser") == "error":
            self._force_check.clear()
            self._force_all = False
            return
        tasks = self._due_tasks()
        if not tasks:
            # 不要在这里清空 _force_check：此刻可能只是被全局间隔或当日上限挡住，
            # 到下一次允许时还要继续处理排队中的条件。
            return
        if self.search_min_gap > 0:
            # 无论有多少任务同时到期，一轮最多发起一次搜索，下一次至少等 min_gap 后。
            tasks = tasks[:1]
        if not self._ensure_browser():
            self._force_check.clear()
            self._force_all = False
            return
        for index, task in enumerate(tasks):
            task_id = int(task["id"])
            self._force_check.discard(task_id)
            if index == len(tasks) - 1:
                self._force_all = False
            try:
                stop_after = self._poll_task(task)
            except Exception as error:  # noqa: BLE001
                log.error("poll crashed for task %s: %s", task_id, traceback.format_exc())
                self._set_state(busy=False, current_task="")
                self.add_activity("检查时出现意外错误，已记录日志", "error")
                stop_after = True
            if stop_after:
                self._force_check.clear()
                self._force_all = False
                break
            if self._stop.is_set():
                break
            # 多个条件时，逐个检查之间稍微停一下。
            if index < len(tasks) - 1:
                self._stop.wait(random.uniform(1.5, 3.0))
        self._force_all = False
        self._set_state(busy=False, current_task="")

    def _record_error(
        self,
        task_id: int,
        error: str,
        checked_at: str,
    ) -> None:
        self.db.record_task_check(
            task_id,
            checked_at=checked_at,
            status="error",
            error=error[:500],
            new_count=0,
        )

    def _poll_task(self, task: dict[str, Any]) -> bool:
        """Poll one task. Returns True if the current round should stop."""
        task_id = int(task["id"])
        label = task.get("name") or task.get("keyword") or f"任务 {task_id}"
        self._set_state(busy=True, current_task=label, message=f"正在检查「{label}」…")
        try:
            page = self._page
            if page is None or page.is_closed():
                page = self._ctx.new_page()
                self._page = page
                page.set_default_timeout(15000)
            self._record_search_attempt()
            payload = self._search_once(page, task["keyword"])
        except LoginRequiredError as error:
            self.db.set_setting("logged_in", "0")
            self._set_state(logged_in=False, busy=False, current_task="")
            self._record_error(task_id, str(error), now_iso())
            self.add_activity("登录状态失效了，请重新打开登录窗口扫码", "warning")
            self._set_state(message="登录已失效，请重新打开登录窗口扫码。")
            return True
        except RiskControlError as error:
            if not self._has_xianyu_login_cookie():
                self.db.set_setting("logged_in", "0")
                self._set_state(logged_in=False, busy=False, current_task="")
                self._record_error(task_id, str(error), now_iso())
                self.add_activity("登录状态失效了，请重新打开登录窗口扫码", "warning")
                self._set_state(message="登录已失效，请重新打开登录窗口扫码。")
                return True
            self.db.record_task_check(
                task_id, checked_at=now_iso(), status="error", error=str(error)[:500]
            )
            self.db.set_setting("monitor_enabled", "0")
            self._set_state(busy=False, current_task="")
            self.add_activity(
                "闲鱼要求验证，已自动暂停自动检查。过一段时间再打开「自动检查」开关。",
                "warning",
            )
            self._set_state(message="疑似触发闲鱼安全验证，已自动暂停自动检查。")
            return True
        except SearchError as error:
            self._record_error(task_id, str(error), now_iso())
            self.add_activity(f"「{label}」检查失败：{error}", "error")
            self._set_state(message=f"「{label}」检查失败，稍后会再试")
            return True
        except Exception as error:  # noqa: BLE001
            text = str(error)
            log.error("search failed for %s: %s\n%s", label, text, traceback.format_exc())
            if any(
                marker in text.lower()
                for marker in ("target closed", "has been closed", "browser has been closed")
            ):
                self._reset_browser_after_crash(error)
                return True
            self._record_error(task_id, text, now_iso())
            self.add_activity(f"「{label}」检查失败，请查看 data/radar.log", "error")
            self._set_state(message=f"「{label}」检查失败，稍后会再试")
            return True

        now = now_iso()
        current = self.db.get_task(task_id)
        if current is None:
            self._set_state(busy=False, current_task="")
            return False

        items = parse_search_payload(payload)
        matched = [item for item in items if match_item(current, item)]
        baseline_round = not current["baseline_done"]
        new_hits: list[dict[str, Any]] = []
        baseline_count = 0
        for item in matched:
            try:
                hit_id, created = self.db.add_hit(
                    task_id, item, is_baseline=baseline_round, found_at=now
                )
            except Exception:  # noqa: BLE001 - task may have been deleted mid-search
                log.warning("could not save hit for task %s:\n%s", task_id, traceback.format_exc())
                continue
            if created and baseline_round:
                baseline_count += 1
            elif created:
                new_hits.append(
                    {
                        **item,
                        "id": hit_id,
                        "task_name": current.get("name") or current.get("keyword"),
                        "task_keyword": current.get("keyword"),
                        "found_at": now,
                    }
                )

        self.db.record_task_check(
            task_id,
            checked_at=now,
            status="ok",
            error=None,
            new_count=len(new_hits),
            baseline_done=True,
        )
        if self.db.get_setting("logged_in", "0") != "1":
            self.db.set_setting("logged_in", "1")
            self._set_state(logged_in=True)

        if baseline_round:
            self.add_activity(
                f"「{label}」首次建档：当前符合条件的有 {len(matched)} 件（不推送，已放进发现列表）",
                "info",
            )
            self._set_state(message=f"「{label}」首次建档完成，共 {len(matched)} 件；之后只提醒新出现的。")
        elif new_hits:
            self.add_activity(f"「{label}」发现 {len(new_hits)} 件新商品！", "success")
            settings = self.db.get_settings()
            results = notify_hits(settings, new_hits)
            if results:
                ok_any = any(result.get("ok") for result in results)
                errors = [result for result in results if not result.get("ok")]
                if ok_any:
                    for hit in new_hits:
                        self.db.set_hit_notified(int(hit["id"]))
                if errors:
                    summary = "；".join(
                        f"{err.get('channel')}: {str(err.get('error'))[:120]}" for err in errors
                    )
                    self._set_state(last_notify_error=summary)
                    self.add_activity("部分提醒没发出去：" + summary, "warning")
                else:
                    self._set_state(last_notify_error="")
            self._set_state(message=f"「{label}」发现 {len(new_hits)} 件新品")
        else:
            self._set_state(message=f"「{label}」已检查，暂时没有新品")

        self._save_browser_state()
        self._set_state(last_poll_at=now, busy=False, current_task="")
        return False
