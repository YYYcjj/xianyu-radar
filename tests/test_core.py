from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from radar.db import Database
from radar.matching import estimate_spread, match_item, parse_search_payload
from radar.nlp import parse_requirement


FIXTURE = Path(__file__).parent / "fixtures" / "search_results.json"


class ParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.items = parse_search_payload(self.payload)
        self.by_id = {item["item_id"]: item for item in self.items}

    def test_payload_parsing(self) -> None:
        self.assertEqual(len(self.items), 4)
        first = self.by_id["900001"]
        self.assertEqual(first["title"], "国行 iPhone 14 Pro 256G 全原装 电池 91%")
        self.assertEqual(first["price"], 3999)
        self.assertEqual(first["area"], "上海 浦东")
        self.assertEqual(first["seller"], "小鱼的数码铺")
        self.assertEqual(first["url"], "https://www.goofish.com/item?id=900001")
        self.assertTrue(first["free_shipping"])
        self.assertIn("验货宝", first["tags"])
        self.assertTrue(first["published_at"])
        self.assertEqual(first["image_url"], "https://img.example.com/iphone.jpg")
        self.assertEqual(self.by_id["900002"]["image_url"], "https://img.example.com/broken.jpg")

    def test_matching(self) -> None:
        task = {
            "min_price": 3000,
            "max_price": 4000,
            "include_terms": ["国行"],
            "exclude_terms": ["拆修", "配件机"],
            "require_free_shipping": False,
            "area_terms": [],
        }
        self.assertTrue(match_item(task, self.by_id["900001"]))
        self.assertFalse(match_item(task, self.by_id["900002"]))  # 拆修
        self.assertFalse(match_item(task, self.by_id["900003"]))  # 港版，不含国行
        self.assertFalse(match_item(task, self.by_id["900004"]))  # 价格低 + 配件机

        task_free = dict(task, require_free_shipping=True)
        self.assertTrue(match_item(task_free, self.by_id["900001"]))

        task_area = dict(task, area_terms=["上海"])
        self.assertTrue(match_item(task_area, self.by_id["900001"]))
        self.assertFalse(match_item(dict(task, area_terms=["北京"]), self.by_id["900001"]))

    def test_spread_filter(self) -> None:
        item = self.by_id["900001"]
        base = {
            "include_terms": ["国行"],
            "exclude_terms": ["拆修", "配件机"],
            "require_free_shipping": False,
            "area_terms": [],
        }
        self.assertEqual(estimate_spread({"resale_price": 4500, "extra_cost": 300}, 3999), 201)
        task = dict(base, resale_price=4500, extra_cost=300, min_spread=200)
        self.assertTrue(match_item(task, item))
        self.assertFalse(match_item(dict(task, min_spread=202), item))
        self.assertFalse(match_item(dict(base, min_spread=200), item))
        self.assertIsNone(estimate_spread(base, 3999))

    def test_malformed_payload_is_safe(self) -> None:
        self.assertEqual(parse_search_payload({}), [])
        self.assertEqual(parse_search_payload({"data": {"resultList": "nope"}}), [])
        self.assertEqual(parse_search_payload(None), [])


class NlpTests(unittest.TestCase):
    def test_full_sentence(self) -> None:
        out = parse_requirement(
            "想收一台 iPhone 14 Pro 256G 国行，预算 4000 以内，不要拆修、配件机，最好包邮"
        )
        self.assertEqual(out["keyword"], "iPhone 14 Pro 256G")
        self.assertEqual(out["max_price"], 4000)
        self.assertIsNone(out["min_price"])
        self.assertEqual(out["include_terms"], ["国行"])
        self.assertEqual(out["exclude_terms"], ["拆修", "配件机"])
        self.assertFalse(out["require_free_shipping"])  # “最好”是偏好，不是硬条件
        self.assertTrue(out["warnings"])

    def test_range_and_chinese_numbers(self) -> None:
        out = parse_requirement("预算 1000 到 2000 元，求一个 Kindle Paperwhite 4，无拆修，不要日版")
        self.assertEqual((out["min_price"], out["max_price"]), (1000, 2000))
        self.assertEqual(out["keyword"], "Kindle Paperwhite 4")
        self.assertIn("拆修", out["exclude_terms"])
        self.assertIn("日版", out["exclude_terms"])

        out = parse_requirement("想收一个国行全新 Switch OLED，三千五以内，不要港版，谢谢")
        self.assertEqual(out["max_price"], 3500)
        self.assertEqual(out["keyword"], "Switch OLED")
        self.assertEqual(sorted(out["include_terms"]), sorted(["全新", "国行"]))
        self.assertEqual(out["exclude_terms"], ["港版"])

    def test_alias_area_and_strict_shipping(self) -> None:
        out = parse_requirement("求购索尼A7M4 单机身，预算1.2万以内，要国行，带发票，上海同城面交")
        self.assertEqual(out["keyword"], "索尼A7M4 单机身")
        self.assertEqual(out["max_price"], 12000)
        self.assertIn("发票", out["include_terms"])
        self.assertIn("国行", out["include_terms"])
        self.assertEqual(out["area_terms"], ["上海"])

        out = parse_requirement("华为手环9 NFC，预算300以内，必须包邮，只要全新正品")
        self.assertTrue(out["require_free_shipping"])
        self.assertIn("全新正品", out["include_terms"])
        self.assertNotIn("全新", out["include_terms"])  # 被更严格的完整词合并
        self.assertEqual(out["keyword"], "华为手环9 NFC")

    def test_empty(self) -> None:
        out = parse_requirement("")
        self.assertEqual(out["keyword"], "")
        self.assertTrue(out["warnings"])

    def test_soft_terms_do_not_become_requirements(self) -> None:
        out = parse_requirement("想买 iPhone 15 Pro，价格3500-4500，爱思全绿，有发票最好")
        self.assertEqual(out["include_terms"], [])
        self.assertNotIn("有发票", out["keyword"])
        self.assertEqual(out["keyword"], "iPhone 15 Pro 爱思全绿")

    def test_no_price_description(self) -> None:
        out = parse_requirement("想收一台 iPad Air 5 64G，不要磕碰，国行")
        self.assertEqual(out["keyword"], "iPad Air 5 64G")
        self.assertIsNone(out["max_price"])
        self.assertIsNone(out["min_price"])
        self.assertEqual(out["include_terms"], ["国行"])
        self.assertIn("磕碰", out["exclude_terms"])


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "radar.db")
        self.task = self.db.create_task(
            {
                "keyword": "iPhone 14 Pro 256G",
                "name": "手机",
                "max_price": 4000,
                "include_terms": ["国行"],
                "exclude_terms": ["拆修"],
                "area_terms": [],
                "require_free_shipping": False,
                "enabled": True,
            }
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_and_edit(self) -> None:
        self.assertEqual(self.task["keyword"], "iPhone 14 Pro 256G")
        self.assertEqual(self.task["include_terms"], ["国行"])
        self.assertFalse(self.task["baseline_done"])
        updated = self.db.update_task(self.task["id"], {"name": "新名字"})
        self.assertEqual(updated["name"], "新名字")
        self.assertFalse(updated["baseline_done"])  # 改名字不重置基线
        updated = self.db.update_task(self.task["id"], {"max_price": 4200})
        self.assertFalse(updated["baseline_done"])  # 改条件要重新建档
        self.assertIsNone(updated["last_checked_at"])

    def test_hits_dedup_and_status(self) -> None:
        item = {
            "item_id": "900001",
            "title": "国行 iPhone 14 Pro 256G",
            "price": 3999,
            "area": "上海",
            "seller": "A",
            "url": "https://www.goofish.com/item?id=900001",
            "image_url": "",
            "tags": [],
            "published_at": None,
        }
        hit_id, created = self.db.add_hit(self.task["id"], item, is_baseline=True)
        self.assertTrue(created)
        same_id, created_again = self.db.add_hit(self.task["id"], item, is_baseline=False)
        self.assertFalse(created_again)
        self.assertEqual(hit_id, same_id)
        stats = self.db.stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["new"], 0)  # 基线不算新提醒
        hit_id2, _ = self.db.add_hit(
            self.task["id"], dict(item, item_id="900002", title="新来的"), is_baseline=False
        )
        self.assertEqual(self.db.stats()["new"], 1)
        self.assertTrue(self.db.set_hit_status(hit_id2, "starred"))
        self.assertEqual(self.db.stats()["starred"], 1)
        self.assertEqual(self.db.mark_all_read(), 1)
        by_id = {hit["id"]: hit for hit in self.db.list_hits()}
        self.assertEqual(by_id[hit_id]["status"], "seen")
        self.assertEqual(by_id[hit_id2]["status"], "starred")  # 已收藏的不动

    def test_spread_fields_saved_and_hits_join(self) -> None:
        updated = self.db.update_task(
            self.task["id"], {"resale_price": 2200, "extra_cost": 50, "min_spread": 500}
        )
        self.assertEqual(updated["resale_price"], 2200)
        self.assertEqual(updated["extra_cost"], 50)
        self.assertEqual(updated["min_spread"], 500)
        item = {
            "item_id": "900001",
            "title": "国行 iPhone 14 Pro 256G",
            "price": 1000,
            "area": "上海",
            "seller": "A",
            "url": "https://www.goofish.com/item?id=900001",
            "image_url": "",
            "tags": [],
            "published_at": None,
        }
        self.db.add_hit(self.task["id"], item, is_baseline=True)
        hit = self.db.list_hits()[0]
        self.assertEqual(hit["task_resale_price"], 2200)
        self.assertEqual(hit["task_extra_cost"], 50)
        self.assertEqual(hit["task_min_spread"], 500)

    def test_old_database_gets_spread_columns(self) -> None:
        old_path = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old_path)
        conn.execute(
            """CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL DEFAULT '', keyword TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '', min_price REAL, max_price REAL,
                include_terms TEXT NOT NULL DEFAULT '[]', exclude_terms TEXT NOT NULL DEFAULT '[]',
                area_terms TEXT NOT NULL DEFAULT '[]', require_free_shipping INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1, baseline_done INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_checked_at TEXT,
                last_status TEXT, last_error TEXT, last_new_count INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.commit()
        conn.close()
        migrated = Database(old_path)
        with migrated.conn() as db_conn:
            columns = {row["name"] for row in db_conn.execute("PRAGMA table_info(tasks)")}
        self.assertIn("resale_price", columns)
        self.assertIn("extra_cost", columns)
        self.assertIn("min_spread", columns)

    def test_settings(self) -> None:
        self.assertEqual(self.db.get_setting("poll_interval"), "600")
        self.assertEqual(self.db.get_setting("monitor_enabled"), "0")
        self.db.set_settings({"poll_interval": "120", "bark_url": "https://api.day.app/abc"})
        self.assertEqual(self.db.get_setting("poll_interval"), "120")
        self.assertEqual(self.db.get_settings()["bark_url"], "https://api.day.app/abc")

    def test_delete_cascades(self) -> None:
        self.db.add_hit(
            self.task["id"],
            {"item_id": "1", "title": "t", "price": 1, "tags": []},
            is_baseline=True,
        )
        self.assertTrue(self.db.delete_task(self.task["id"]))
        self.assertEqual(self.db.stats()["total"], 0)


if __name__ == "__main__":
    unittest.main()
