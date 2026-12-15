#!/usr/bin/env python3
"""Entry point: python app.py [--port 8787] [--data-dir ./data] [--no-open]."""

from __future__ import annotations

import argparse
import errno
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

from radar import __version__
from radar import gitbackup
from radar.db import Database
from radar.engine import RadarEngine
from radar.server import build_server


ROOT = Path(__file__).resolve().parent


def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    file_handler = RotatingFileHandler(
        data_dir / "radar.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)


def find_running_instance(port: int) -> str | None:
    """If a radar is already listening near this port, reuse it instead of starting twice."""
    for offset in range(10):
        candidate = port + offset
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{candidate}/api/health", timeout=0.4
            ) as response:
                info = json.loads(response.read(2000).decode("utf-8"))
            if isinstance(info, dict) and info.get("app") == "xianyu-radar":
                return f"http://127.0.0.1:{candidate}"
        except Exception:  # noqa: BLE001
            continue
    return None


def start_keepwarm(log: logging.Logger) -> None:
    """On Render, keep the free instance from spinning down after 15 idle minutes."""
    external = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    hostname = (os.environ.get("RENDER_EXTERNAL_HOSTNAME") or "").strip()
    if not external and hostname:
        external = "https://" + hostname
    if not external or os.environ.get("XR_KEEPWARM", "1") == "0":
        return
    target = external.rstrip("/") + "/api/health"

    def loop() -> None:
        log.info("Render keep-warm enabled: pinging %s every 9 minutes", target)
        while True:
            time.sleep(540)
            try:
                with urllib.request.urlopen(target, timeout=40) as response:
                    response.read(500)
            except Exception as error:  # noqa: BLE001
                log.warning("keep-warm ping failed: %s", error)

    threading.Thread(target=loop, name="render-keepwarm", daemon=True).start()


def main() -> int:
    try:
        default_port = int(os.environ.get("PORT") or 8787)
    except ValueError:
        default_port = 8787
    parser = argparse.ArgumentParser(description="闲鱼上新雷达 · 本地商品监控")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认只允许本机访问）")
    parser.add_argument("--port", type=int, default=default_port, help="端口（默认 8787；云端读取 PORT）")
    parser.add_argument(
        "--data-dir", default=str(ROOT / "data"), help="数据目录（数据库、浏览器登录态）"
    )
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args()

    existing = find_running_instance(args.port)
    if existing:
        print(f"闲鱼上新雷达已经在运行：{existing}")
        print("直接打开这个地址即可，不需要再启动一个。")
        if not args.no_open:
            try:
                webbrowser.open(existing)
            except Exception:  # noqa: BLE001
                pass
        return 0

    data_dir = Path(args.data_dir).expanduser().resolve()
    setup_logging(data_dir)
    log = logging.getLogger("radar")
    log.info("starting xianyu radar %s, data dir %s", __version__, data_dir)

    # 云端（Render）上数据目录是临时的：启动时从私有 GitHub 仓库恢复快照。
    try:
        gitbackup.restore_if_configured(data_dir)
    except Exception:  # noqa: BLE001
        log.warning("backup restore raised an error", exc_info=True)

    db = Database(data_dir / "radar.db")
    backup_worker = gitbackup.start_backup_worker(data_dir)
    engine = RadarEngine(db, data_dir)
    engine.start()

    server = None
    port = args.port
    for offset in range(10):
        candidate_port = args.port + offset
        try:
            server = build_server(host=args.host, port=candidate_port, db=db, engine=engine)
            port = candidate_port
            break
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                log.warning("port %s is in use", candidate_port)
                continue
            log.error("could not start server: %s", error)
            engine.stop()
            return 1
    if server is None:
        log.error("没有可用端口：%s 开始的 10 个端口都被占用了", args.port)
        engine.stop()
        return 1

    host_for_url = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    url = f"http://{host_for_url}:{port}"
    try:
        (data_dir / "site-url.txt").write_text(url + "\n", encoding="utf-8")
    except OSError:
        pass
    print("\n" + "=" * 56)
    print(f"  闲鱼上新雷达已启动：{url}")
    print("  保持这个终端窗口开着；按 Ctrl+C 退出。")
    print("  第一次用：在网页里点「打开闲鱼登录窗口」，扫码登录后再验证。")
    print("=" * 56 + "\n")

    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    start_keepwarm(log)

    def _handle_sigterm(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError):
        pass

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        engine.stop()
        try:
            engine.join(timeout=8)
        except Exception:  # noqa: BLE001
            pass
        if backup_worker is not None:
            backup_worker.stop()
            try:
                backup_worker.join(timeout=8)
            except Exception:  # noqa: BLE001
                pass
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
