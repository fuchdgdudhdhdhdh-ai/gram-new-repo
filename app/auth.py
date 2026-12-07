"""Проверка подписи данных, которые Telegram передаёт мини-приложению."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_AGE = 24 * 3600


class AuthError(Exception):
    pass


def validate_init_data(init_data: str, bot_token: str, now: float | None = None,
                       max_age: int = MAX_AGE) -> dict:
    """Возвращает {'user': {...}, 'start_param': str}. Без верной подписи — AuthError."""
    if not init_data or len(init_data) > 4096:
        raise AuthError("empty")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    given = pairs.pop("hash", "")
    if not given:
        raise AuthError("no hash")
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        raise AuthError("bad signature")
    try:
        issued = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", ""))
        int(user["id"])
    except (ValueError, KeyError, TypeError):
        raise AuthError("bad payload") from None
    if (now if now is not None else time.time()) - issued > max_age:
        raise AuthError("expired")
    return {"user": user, "start_param": pairs.get("start_param", "")}
