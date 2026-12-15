from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from radar import gitbackup
from radar.auth import hash_password
from radar.db import Database


class SnapshotTests(unittest.TestCase):
    def test_snapshot_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as target:
            source_dir, target_dir = Path(source), Path(target)
            db = Database(source_dir / "radar.db")
            db.create_user("owner", hash_password("password123"), is_admin=True)
            state = {"cookies": [{"name": "x", "value": "y", "domain": "example.com"}]}
            (source_dir / "browser-state.json").write_text(json.dumps(state), encoding="utf-8")

            blob = gitbackup._make_snapshot(source_dir)
            self.assertIsNotNone(blob)
            self.assertTrue(gitbackup._extract_snapshot(blob, target_dir))

            restored = Database(target_dir / "radar.db")
            self.assertEqual(restored.count_users(), 1)
            self.assertEqual(restored.list_users()[0]["username"], "owner")
            self.assertEqual(
                json.loads((target_dir / "browser-state.json").read_text(encoding="utf-8")),
                state,
            )

    def test_backup_config_requires_both_env_vars(self) -> None:
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(gitbackup.backup_config())
        with patch.dict(
            os.environ,
            {"XR_BACKUP_REPO": "me/data", "XR_BACKUP_TOKEN": "t"},
            clear=True,
        ):
            cfg = gitbackup.backup_config()
            self.assertEqual(cfg["repo"], "me/data")
            self.assertEqual(cfg["branch"], "main")


if __name__ == "__main__":
    unittest.main()
