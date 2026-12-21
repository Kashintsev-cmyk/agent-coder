from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from typing import Any


def verify_telegram_login(
    data: Mapping[str, str], bot_token: str, *, max_age: int = 86_400
) -> int | None:
    """Verify Telegram Login Widget data and return its user ID."""
    supplied_hash = data.get("hash", "")
    auth_date = data.get("auth_date", "")
    user_id = data.get("id", "")
    if not bot_token or not supplied_hash or not auth_date or not user_id:
        return None
    try:
        timestamp = int(auth_date)
        parsed_id = int(user_id)
    except (TypeError, ValueError):
        return None
    if (
        parsed_id <= 0
        or timestamp > time.time() + 60
        or time.time() - timestamp > max_age
    ):
        return None

    fields = sorted((key, value) for key, value in data.items() if key != "hash")
    check_string = "\n".join(f"{key}={value}" for key, value in fields)
    secret_key = hashlib.sha256(bot_token.encode()).digest()
    expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied_hash):
        return None
    return parsed_id


def verify_access_key(key: str, expected_hash: str) -> bool:
    if not expected_hash or not key or len(key) > 256:
        return False
    digest = hashlib.sha256(key.encode()).hexdigest()
    return hmac.compare_digest(digest, expected_hash)


def issue_session(secret: str, user_id: int) -> str:
    """Create an opaque signed session token with an expiry."""
    expires = int(time.time()) + 7 * 24 * 60 * 60
    nonce = secrets.token_urlsafe(24)
    payload = f"{user_id}:{expires}:{nonce}"
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}:{signature}"


def verify_session(secret: str, token: str | None) -> int | None:
    if not secret or not token:
        return None
    try:
        user_id, expires, nonce, supplied = token.split(":", 3)
        payload = f"{user_id}:{expires}:{nonce}"
        parsed_id = int(user_id)
        expiry = int(expires)
    except (TypeError, ValueError):
        return None
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if (
        parsed_id <= 0
        or expiry < time.time()
        or not hmac.compare_digest(expected, supplied)
    ):
        return None
    return parsed_id


def csrf_token(secret: str, session_token: str) -> str:
    return hmac.new(secret.encode(), session_token.encode(), hashlib.sha256).hexdigest()


def verify_csrf(secret: str, session_token: str | None, supplied: str | None) -> bool:
    if not session_token or not supplied:
        return False
    expected = csrf_token(secret, session_token)
    return hmac.compare_digest(expected, supplied)


def json_safe(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
