import base64
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import open_database  # noqa: E402
from app.services import Service  # noqa: E402
from app.ton import crc16  # noqa: E402

ADMIN = 1000


def make_address(seed: int = 1, tag: int = 0x11) -> str:
    raw = bytes([tag, 0]) + bytes([seed]) * 32
    raw += crc16(raw).to_bytes(2, "big")
    return base64.urlsafe_b64encode(raw).decode()


class Clock:
    def __init__(self, t=1_800_000_000):   # 2027-01-15 ~ 08:00 MSK
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cfg():
    return Config(bot_token="123:abc", admin_ids=(ADMIN, ADMIN + 1),
                  deposit_address=make_address(9), public_url="https://example.test")


@pytest.fixture
def svc(cfg, clock):
    # TEST_DATABASE_URL=postgresql://... прогонит все тесты на настоящем Postgres
    # (таблицы перед каждым тестом очищаются, берите отдельную тестовую базу!)
    url = os.environ.get("TEST_DATABASE_URL")
    db = open_database(url or ":memory:")
    if url:
        db.wipe()
    s = Service(db, cfg, clock)
    s.bot_username = "gram_bot"
    yield s
    if url:
        db.close()


def outbox(svc, chat_id=None, method=None):
    rows = svc.db.all("SELECT * FROM outbox ORDER BY id")
    out = []
    for r in rows:
        if chat_id is not None and r["chat_id"] != chat_id:
            continue
        if method and r["method"] != method:
            continue
        out.append(json.loads(r["payload"]))
    return out


def texts(svc, chat_id):
    return [m.get("text") or m.get("caption", "") for m in outbox(svc, chat_id)]


def new_user(svc, uid, start=""):
    svc.touch_user({"id": uid, "first_name": f"U{uid}", "username": f"u{uid}"}, start)
    return uid


def fund(svc, uid, nano):
    from app.ton import Incoming
    svc.add_deposit(Incoming(f"hash-{uid}-{nano}-{svc.now()}", 1, "EQsrc", nano, str(uid)))
