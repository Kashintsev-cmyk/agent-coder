from __future__ import annotations

import hashlib
import hmac
import time

from agent_coder.web_auth import (
    csrf_token,
    issue_session,
    verify_access_key,
    verify_csrf,
    verify_session,
    verify_telegram_login,
)


def telegram_data(
    bot_token: str, user_id: int, auth_date: int | None = None
) -> dict[str, str]:
    payload = {
        "id": str(user_id),
        "first_name": "Test",
        "auth_date": str(auth_date or int(time.time())),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
    secret = hashlib.sha256(bot_token.encode()).digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return payload


def test_telegram_login_signature_and_freshness() -> None:
    token = "bot-token"
    data = telegram_data(token, 123)
    assert verify_telegram_login(data, token) == 123
    assert verify_telegram_login(data, "wrong-token") is None
    stale = telegram_data(token, 123, int(time.time()) - 86_401)
    assert verify_telegram_login(stale, token) is None


def test_signed_session_expiry_and_csrf() -> None:
    secret = "test-secret"
    session = issue_session(secret, 321)
    assert verify_session(secret, session) == 321
    assert verify_session("different-secret", session) is None
    token = csrf_token(secret, session)
    assert verify_csrf(secret, session, token)
    assert not verify_csrf(secret, session, "bad-token")


def test_owner_access_key():
    key = "test-access-key"
    expected = hashlib.sha256(key.encode()).hexdigest()
    assert verify_access_key(key, expected)
    assert not verify_access_key("wrong", expected)
    assert not verify_access_key("", expected)
    assert not verify_access_key(key, "")
    assert not verify_access_key("x" * 257, expected)
