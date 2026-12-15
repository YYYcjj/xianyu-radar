from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from radar.auth import (
    AuthError,
    hash_password,
    validate_password,
    validate_username,
    verify_password,
)
from radar.db import Database
from radar.server import LoginThrottle


class PasswordAndUsernameTests(unittest.TestCase):
    def test_password_roundtrip(self) -> None:
        encoded = hash_password("correct horse battery")
        self.assertNotIn("correct horse", encoded)
        self.assertTrue(verify_password("correct horse battery", encoded))
        self.assertFalse(verify_password("wrong password", encoded))

    def test_validation(self) -> None:
        self.assertEqual(validate_username(" 小鱼_01 "), "小鱼_01")
        with self.assertRaises(AuthError):
            validate_username("a")
        with self.assertRaises(AuthError):
            validate_username("has space")
        self.assertEqual(validate_password("12345678"), "12345678")
        with self.assertRaises(AuthError):
            validate_password("short")


class AccountDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "radar.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_first_account_and_sessions(self) -> None:
        self.assertEqual(self.db.count_users(), 0)
        code = self.db.get_setting("invite_code")
        self.assertEqual(len(code), 10)
        admin = self.db.create_user("admin", hash_password("password123"), is_admin=True)
        self.assertEqual(self.db.count_users(), 1)
        self.assertTrue(admin["is_admin"])
        with self.assertRaises(ValueError):
            self.db.create_user("ADMIN", hash_password("password123"))  # case-insensitive unique
        acct = self.db.get_user_by_username("Admin")
        self.assertIsNotNone(acct)
        self.assertIn("password_hash", acct)
        self.assertNotIn("password_hash", self.db.list_users()[0])

        token = self.db.create_session(admin["id"])
        user = self.db.user_for_session(token)
        self.assertEqual(user["username"], "admin")
        self.assertIsNone(self.db.user_for_session("bogus"))

        second = self.db.create_session(admin["id"])
        self.db.delete_other_sessions(admin["id"], token)
        self.assertIsNotNone(self.db.user_for_session(token))
        self.assertIsNone(self.db.user_for_session(second))

        self.db.delete_session(token)
        self.assertIsNone(self.db.user_for_session(token))

    def test_member_removal_drops_sessions(self) -> None:
        admin = self.db.create_user("admin", hash_password("password123"), is_admin=True)
        member = self.db.create_user("friend", hash_password("password123"))
        token = self.db.create_session(member["id"])
        self.assertIsNotNone(self.db.user_for_session(token))
        self.assertTrue(self.db.delete_user(member["id"]))
        self.assertIsNone(self.db.user_for_session(token))
        self.assertEqual(self.db.count_users(), 1)

        new_code = self.db.rotate_invite_code()
        self.assertNotEqual(new_code, "")
        self.assertEqual(self.db.get_setting("invite_code"), new_code)
        self.assertTrue(admin["is_admin"])


class ThrottleTests(unittest.TestCase):
    def test_blocks_after_limit_and_clears(self) -> None:
        throttle = LoginThrottle(limit=2, window_seconds=60)
        self.assertEqual(throttle.blocked_for("ip1"), 0)
        throttle.fail("ip1")
        self.assertEqual(throttle.blocked_for("ip1"), 0)
        throttle.fail("ip1")
        self.assertGreater(throttle.blocked_for("ip1"), 0)
        self.assertEqual(throttle.blocked_for("ip2"), 0)
        throttle.clear("ip1")
        self.assertEqual(throttle.blocked_for("ip1"), 0)


if __name__ == "__main__":
    unittest.main()
