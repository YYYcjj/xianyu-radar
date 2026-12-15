from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from radar.db import Database
from radar.engine import (
    LoginRequiredError,
    RadarEngine,
    RiskControlError,
)


FIXTURE = Path(__file__).parent / "fixtures" / "search_results.json"


class DummyPage:
    def is_closed(self) -> bool:
        return False


class EnginePollingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db = Database(root / "radar.db")
        self.db.set_settings({"notify_macos": "0"})
        self.engine = RadarEngine(self.db, root / "data")
        self.engine._page = DummyPage()
        self.engine._state["logged_in"] = True
        self.payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.task = self.db.create_task(
            {
                "keyword": "iPhone 14 Pro 256G",
                "min_price": 3000,
                "max_price": 4000,
                "include_terms": ["国行"],
                "exclude_terms": ["拆修", "配件机"],
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_first_poll_builds_baseline_then_alerts_only_new(self) -> None:
        self.engine._search_once = lambda page, keyword: self.payload  # type: ignore[method-assign]
        with patch("radar.engine.notify_hits", return_value=[]) as notify:
            self.engine._poll_task(self.task)
            notify.assert_not_called()
        task = self.db.get_task(self.task["id"])
        self.assertTrue(task["baseline_done"])
        self.assertEqual(task["last_status"], "ok")
        self.assertEqual(task["last_new_count"], 0)
        hits = self.db.list_hits()
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["is_baseline"])
        self.assertEqual(hits[0]["item_id"], "900001")
        self.assertEqual(self.db.stats()["new"], 0)

        # 同样的结果再拉一次：不重复、不提醒。
        self.engine._poll_task(task)
        self.assertEqual(len(self.db.list_hits()), 1)

        # 新出现一件符合条件的商品 -> 入库为“新提醒”并调用通知。
        newer = copy.deepcopy(self.payload["data"]["resultList"][0])
        newer["data"]["item"]["main"]["exContent"]["itemId"] = "900099"
        newer["data"]["item"]["main"]["exContent"]["title"] = "国行 iPhone 14 Pro 256G 新上架"
        newer["data"]["item"]["main"]["exContent"]["price"] = [{"text": "¥"}, {"text": "3900"}]
        newer["data"]["item"]["main"]["targetUrl"] = "fleamarket://item?id=900099"
        self.payload["data"]["resultList"].append(newer)
        with patch(
            "radar.engine.notify_hits",
            return_value=[{"channel": "macos", "ok": True, "error": ""}],
        ) as notify:
            self.engine._poll_task(task)
            notify.assert_called_once()
            notified_hits = notify.call_args.args[1]
            self.assertEqual([item["item_id"] for item in notified_hits], ["900099"])
            self.assertEqual(notified_hits[0]["task_name"], "iPhone 14 Pro 256G")
        hits = self.db.list_hits()
        self.assertEqual(len(hits), 2)
        new_hit = next(hit for hit in hits if hit["item_id"] == "900099")
        self.assertFalse(new_hit["is_baseline"])
        self.assertEqual(new_hit["status"], "new")
        self.assertTrue(new_hit["notified"])
        self.assertEqual(self.db.stats()["new"], 1)
        self.assertEqual(self.db.get_task(task["id"])["last_new_count"], 1)

    def test_login_required_from_search(self) -> None:
        def fail(page, keyword):
            raise LoginRequiredError("闲鱼要求登录")

        self.engine._search_once = fail  # type: ignore[method-assign]
        self.engine._poll_task(self.task)
        task = self.db.get_task(self.task["id"])
        self.assertFalse(task["baseline_done"])
        self.assertEqual(task["last_status"], "error")
        self.assertIn("登录", task["last_error"])
        self.assertFalse(self.engine.snapshot()["logged_in"])
        self.assertEqual(self.db.get_setting("logged_in"), "0")


    def test_login_cookie_detection_uses_unb_only(self) -> None:
        class Ctx:
            def __init__(self, cookies):
                self._cookies = cookies

            def cookies(self):
                return self._cookies

        self.engine._ctx = Ctx([{"name": "cookie2", "value": "x"}])
        self.assertFalse(self.engine._has_xianyu_login_cookie())
        self.engine._ctx = Ctx([{"name": "unb", "value": "123"}])
        self.assertTrue(self.engine._has_xianyu_login_cookie())
        self.engine._ctx = None

    def test_global_search_budget_blocks_bursts(self) -> None:
        # 正常到期时有任务（默认自动检查关闭，需要用户显式打开）
        self.assertEqual(self.engine._due_tasks(), [])
        self.db.set_settings({"monitor_enabled": "1"})
        self.assertTrue(self.engine._due_tasks())
        self.engine._last_search_epoch = time.time()
        self.assertEqual(self.engine._due_tasks(), [])

        self.engine._last_search_epoch = 0.0
        self.engine._reset_search_day_if_needed()
        self.engine._search_count_today = self.engine.daily_search_limit
        self.assertEqual(self.engine._due_tasks(), [])
        self.assertIn("安全上限", self.engine.snapshot()["message"])

    def test_poll_jitter_delays_due_within_range(self) -> None:
        self.db.set_settings({"monitor_enabled": "1"})
        self.engine.poll_jitter = 60.0
        now = datetime.now(timezone.utc)
        self.db.record_task_check(
            self.task["id"],
            checked_at=(now - timedelta(seconds=599.9)).isoformat(),
            status="ok",
        )
        self.assertEqual(self.engine._due_tasks(), [])

        last_ts = now.timestamp() - 600
        first = self.engine._schedule_jitter(self.task["id"], last_ts, 600)
        second = self.engine._schedule_jitter(self.task["id"], last_ts, 600)
        self.assertEqual(first, second)
        self.assertGreaterEqual(first, 0.0)
        self.assertLessEqual(first, 60.0)

        self.db.record_task_check(
            self.task["id"],
            checked_at=(now - timedelta(seconds=662)).isoformat(),
            status="ok",
        )
        self.assertTrue(self.engine._due_tasks())

    def test_payload_validation_catches_unauthenticated_http_200(self) -> None:
        unauth = {
            "ret": ["RGV587_ERROR::SM::哎哟喂,被挤爆啦,请稍后重试!"],
            "data": {"url": "https://passport.goofish.com/mini_login.htm?lang=zh_cn"},
        }
        with self.assertRaises(RiskControlError):
            self.engine._validate_search_payload(unauth)
        self.engine._validate_search_payload({"ret": ["SUCCESS::调用成功"], "data": {}})
        with self.assertRaises(Exception):
            self.engine._validate_search_payload({"ret": ["SOME_ERROR"], "data": {}})


if __name__ == "__main__":
    unittest.main()
