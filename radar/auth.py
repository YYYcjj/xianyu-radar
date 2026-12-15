"""Password hashing, usernames, invite codes and session-token helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import unicodedata


PBKDF2_ITERATIONS = 220_000
SESSION_DAYS = 30
_USERNAME_RE = re.compile(r"^[\w.\-]{2,24}$", re.UNICODE)


class AuthError(ValueError):
    pass


def clean_username(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def normalize_username(value: object) -> str:
    return clean_username(value).casefold()


def validate_username(value: object) -> str:
    username = clean_username(value)
    if not username:
        raise AuthError("请填写用户名")
    if not _USERNAME_RE.fullmatch(username):
        raise AuthError("用户名要用 2–24 个字母、数字、下划线或中文，不能有空格")
    return username


def validate_password(value: object) -> str:
    password = str(value or "")
    if len(password) < 8:
        raise AuthError("密码至少 8 位")
    if len(password) > 200:
        raise AuthError("密码太长了")
    return password


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_b64, digest_b64 = str(encoded).split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_invite_code() -> str:
    """Ten uppercase hex chars: easy to read out, not practical to guess."""
    return secrets.token_hex(5).upper()


def clean_invite_code(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()
