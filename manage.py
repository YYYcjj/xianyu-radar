#!/usr/bin/env python3
"""账号小工具：忘记管理员密码、查看成员、重置邀请码时用。

用法：
    .venv/bin/python manage.py list-users
    .venv/bin/python manage.py set-password owner
    .venv/bin/python manage.py create-user friend
    .venv/bin/python manage.py reset-invite
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from radar.auth import (
    AuthError,
    hash_password,
    validate_password,
    validate_username,
)
from radar.db import Database


ROOT = Path(__file__).resolve().parent


def prompt_password(label: str = "新密码") -> str:
    while True:
        try:
            first = getpass.getpass(f"{label}（至少 8 位）: ")
            validate_password(first)
            second = getpass.getpass("再输一次: ")
        except AuthError as error:
            print(str(error))
            continue
        if first != second:
            print("两次输入不一样，请重来。")
            continue
        return first


def main() -> int:
    parser = argparse.ArgumentParser(description="闲鱼上新雷达 · 账号管理")
    parser.add_argument(
        "--data-dir",
        default=str(ROOT / "data"),
        help="数据目录（默认 ./data，需与 app.py 使用的一致）",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list-users", help="列出成员")
    for name, help_text in (
        ("set-password", "重设某个账号的密码（会让该账号其他登录失效）"),
        ("create-user", "直接创建一个成员账号"),
    ):
        child = sub.add_parser(name, help=help_text)
        child.add_argument("username")
        if name == "create-user":
            child.add_argument("--admin", action="store_true", help="设为管理员")
    sub.add_parser("reset-invite", help="生成新的邀请码")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).expanduser().resolve()
    db_path = data_dir / "radar.db"
    if not db_path.exists():
        print(f"找不到数据库：{db_path}。先启动过一次 app.py 再使用这个命令。")
        return 1
    db = Database(db_path)

    if args.command == "list-users":
        users = db.list_users()
        if not users:
            print("还没有任何账号。先打开网站创建管理员账号。")
        for user in users:
            flag = "管理员" if user["is_admin"] else "成员"
            print(f'{user["id"]:>3}  {user["username"]:<20} {flag}  加入于 {user["created_at"]}')
        return 0

    if args.command == "set-password":
        account = db.get_user_by_username(args.username)
        if account is None:
            print(f"找不到账号：{args.username}")
            return 1
        password = prompt_password()
        db.set_user_password(int(account["id"]), hash_password(password))
        db.delete_user_sessions(int(account["id"]))
        print(f"已更新「{account['username']}」的密码，该账号的旧登录已全部失效。")
        return 0

    if args.command == "create-user":
        try:
            username = validate_username(args.username)
        except AuthError as error:
            print(str(error))
            return 1
        password = prompt_password()
        try:
            user = db.create_user(username, hash_password(password), is_admin=args.admin)
        except ValueError as error:
            print(str(error))
            return 1
        print(f"已创建{'管理员' if user['is_admin'] else '成员'}账号：{user['username']}")
        return 0

    if args.command == "reset-invite":
        code = db.rotate_invite_code()
        print(f"新的邀请码：{code}")
        print("旧邀请码已经失效。")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
