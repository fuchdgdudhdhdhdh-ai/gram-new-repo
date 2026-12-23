import asyncio
import base64
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from starlette.testclient import TestClient

from app.auth import AuthError, validate_init_data
from app.deposits import OLD_WALLET_GRACE, poll_old, poll_once
from app.main import create_app
from app.money import NANO
from app.ton import comment_from_boc, normalize_address, parse_incoming
from conftest import ADMIN, make_address, outbox, texts

TOKEN = "123:abc"


def init_data(user_id, name="Тест", start_param="", age=0, token=TOKEN):
    fields = {
        "auth_date": str(int(time.time()) - age),
        "user": json.dumps({"id": user_id, "first_name": name}, ensure_ascii=False),
        "query_id": "AAA",
    }
    if start_param:
        fields["start_param"] = start_param
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


# ---------- подпись Telegram ----------

def test_init_data_validation():
    ok = validate_init_data(init_data(5, start_param="ref_1"), TOKEN)
    assert ok["user"]["id"] == 5 and ok["start_param"] == "ref_1"
    with pytest.raises(AuthError):
        validate_init_data(init_data(5, token="999:zzz"), TOKEN)
    with pytest.raises(AuthError):
        validate_init_data(init_data(5, age=90_000), TOKEN)
    with pytest.raises(AuthError):
        validate_init_data(init_data(5).replace("id%22%3A+5", "id%22%3A+6"), TOKEN)
    with pytest.raises(AuthError):
        validate_init_data("", TOKEN)


# ---------- TON ----------

def test_address_checksum():
    addr = make_address(3)
    assert normalize_address(addr).startswith("0:")
    assert normalize_address(addr) == normalize_address(make_address(3, tag=0x51))
    raw = normalize_address(addr)
    assert normalize_address(raw) == raw
    with pytest.raises(ValueError):
        normalize_address(addr[:-1] + ("A" if addr[-1] != "A" else "B"))
    with pytest.raises(ValueError, match="тестов"):
        normalize_address(make_address(3, tag=0x91))


def _boc_with_text(text: str) -> str:
    data = b"\x00\x00\x00\x00" + text.encode()
    cell = bytes([0, len(data) * 2]) + data
    body = (bytes.fromhex("b5ee9c72") + bytes([0x01, 0x01, 0x01, 0x01, 0x00, len(cell), 0x00])
            + cell)
    return base64.b64encode(body).decode()


def test_comment_from_boc():
    assert comment_from_boc(_boc_with_text("12345")) == "12345"
    assert comment_from_boc(_boc_with_text("привет")) == "привет"
    assert comment_from_boc("AAAA") is None
    assert comment_from_boc("!!!") is None


def tx(lt, value=2 * NANO, comment="42", **over):
    base = {
        "hash": f"h{lt}", "lt": str(lt), "finality": "finalized",
        "description": {"aborted": False},
        "in_msg": {"source": "EQsender", "value": str(value), "bounced": False,
                   "message_content": {"decoded": {"type": "text_comment", "comment": comment}}},
        "out_msgs": [],
    }
    base.update(over)
    return base


def test_parse_incoming_filters():
    assert parse_incoming(tx(1)).comment == "42"
    assert parse_incoming(tx(1)).amount == 2 * NANO
    assert parse_incoming(tx(1, finality="pending")) is None
    assert parse_incoming(tx(1, emulated=True)) is None
    ext = tx(1)
    ext["in_msg"]["source"] = None                       # внешнее сообщение, не перевод
    assert parse_incoming(ext) is None
    bounced = tx(1)
    bounced["in_msg"]["bounced"] = True
    assert parse_incoming(bounced) is None
    refunded = tx(1)
    refunded["out_msgs"] = [{"bounced": True}]
    assert parse_incoming(refunded) is None
    via_boc = tx(1)
    via_boc["in_msg"]["message_content"] = {"body": _boc_with_text("77")}
    assert parse_incoming(via_boc).comment == "77"


def test_poll_once_credits_once_and_keeps_cursor(svc):
    svc.touch_user({"id": 42, "first_name": "A"})
    calls = []
    pages = [[tx(10), tx(11, comment="нет такого")], []]

    def fetch(start_lt, start_utime):
        calls.append(start_lt)
        return pages.pop(0) if pages else []

    assert asyncio.run(poll_once(svc, fetch)) == 2          # оба перевода записаны
    assert svc.user(42)["balance"] == 2 * NANO              # но зачислен только тот, что с id
    assert svc.db.one("SELECT COUNT(*) FROM deposits WHERE user_id IS NULL")[0] == 1
    assert svc.db.get("deposit_lt") == "12"
    # тот же перевод пришёл снова (перезапуск, повтор API) — второй раз не зачисляется
    assert asyncio.run(poll_once(svc, lambda **kw: [tx(10)])) == 0
    assert svc.user(42)["balance"] == 2 * NANO


def test_poll_waits_for_finality(svc):
    svc.touch_user({"id": 42, "first_name": "A"})
    asyncio.run(poll_once(svc, lambda **kw: [tx(10, finality="pending")]))
    assert svc.user(42)["balance"] == 0 and svc.db.get("deposit_lt") is None
    asyncio.run(poll_once(svc, lambda **kw: [tx(10)]))
    assert svc.user(42)["balance"] == 2 * NANO


# ---------- HTTP ----------

@pytest.fixture
def client(cfg, tmp_path):
    cfg.db_path = str(tmp_path / "t.db")
    app = create_app(cfg, background=False)
    with TestClient(app) as c:
        c.svc = app.state.service
        yield c


def post(client, path, user=5, body=None, **kw):
    return client.post(path, json=body or {}, headers={"X-Init-Data": init_data(user, **kw)})


def test_api_requires_valid_signature(client):
    assert client.post("/api/state", json={}).status_code == 401
    r = client.post("/api/state", json={}, headers={"X-Init-Data": init_data(5, token="1:x")})
    assert r.status_code == 401


def test_state_and_referral_from_start_param(client):
    post(client, "/api/state", user=1)
    r = post(client, "/api/state", user=2, start_param="ref_1")
    assert r.status_code == 200 and r.json()["me"]["id"] == 2
    assert client.svc.user(1)["tickets"] == 10
    s = post(client, "/api/state", user=1).json()
    assert s["ref"]["invited"] == 1 and s["me"]["tickets"] == 10
    assert s["cfg"]["address"] == client.svc.config.deposit_address


def test_admin_endpoints_are_protected(client):
    assert post(client, "/api/admin/state", user=5).status_code == 403
    assert post(client, "/api/admin/rate", user=5, body={"rate": "1"}).status_code == 403
    assert post(client, "/api/admin/state", user=ADMIN).status_code == 200


def test_sell_over_http_and_error_messages(client):
    post(client, "/api/state", user=5)
    from app.ton import Incoming
    client.svc.add_deposit(Incoming("hx", 1, "EQ", 4 * NANO, "5"))
    body = {"amount": "2", "phone": "+7 912 345 67 89", "bank": "Сбер", "name": "Иван",
            "rate": "8000", "key": "abcdefgh1"}
    assert post(client, "/api/sell", user=5, body=body).status_code == 200
    again = post(client, "/api/sell", user=5, body=body)
    assert again.status_code == 200
    assert client.svc.db.one("SELECT COUNT(*) FROM sells")[0] == 1
    bad = post(client, "/api/sell", user=5, body={**body, "key": "zzzzzzzz2", "amount": "9"})
    assert bad.status_code == 400 and "Недостаточно" in bad.json()["error"]
    st = post(client, "/api/state", user=5).json()
    assert st["me"]["balance"] == str(2 * NANO) and st["sells"][0]["payout"] == 16000


def test_buy_flow_over_http(client):
    post(client, "/api/state", user=5)
    assert post(client, "/api/admin/rate", user=ADMIN, body={"rate": "95"}).status_code == 200
    r = post(client, "/api/buy", user=5, body={"amount": "5000", "rate": "9500"})
    assert r.status_code == 200
    assert post(client, "/api/admin/order", user=ADMIN,
                body={"amount": "5000", "rate": "95"}).status_code == 200
    st = post(client, "/api/state", user=5).json()
    assert st["buy"]["status"] == "offered"
    assert st["buy"]["order"]["gram"] == "52631500000"        # 52,6315 GRAM
    ids = {"id": st["buy"]["id"], "order": st["buy"]["order"]["id"]}
    assert post(client, "/api/buy/accept", user=5, body=ids).status_code == 200
    # чужой пользователь не может трогать чужую заявку
    post(client, "/api/state", user=6)
    assert post(client, "/api/buy/cancel", user=6, body={"id": ids["id"]}).status_code == 400
    # реквизиты скрыты, пока админ их не ввёл
    assert "requisites" not in post(client, "/api/state", user=5).json()["buy"]
    client.svc.set_requisites(ADMIN, ids["id"], "Сбер 2202 0000 0000 0000")
    st = post(client, "/api/state", user=5).json()["buy"]
    assert st["status"] == "await_payment" and "2202" in st["requisites"]
    assert post(client, "/api/buy/paid", user=5, body={"id": ids["id"]}).status_code == 200
    client.svc.submit_receipt(5, "FILEID")
    bad = post(client, "/api/buy/address", user=5, body={"id": ids["id"], "address": "abc"})
    assert bad.status_code == 400
    good = post(client, "/api/buy/address", user=5,
                body={"id": ids["id"], "address": make_address(4)})
    assert good.status_code == 200
    assert post(client, "/api/state", user=5).json()["buy"]["status"] == "review"


def test_webhook_secret_and_start_command(client):
    secret = client.svc.config.webhook_secret
    update = {"update_id": 1, "message": {"chat": {"type": "private", "id": 5}, "from":
              {"id": 5, "first_name": "Аня"}, "text": "/start"}}
    assert client.post(f"/tg/{secret}", json=update).status_code == 403
    r = client.post(f"/tg/{secret}", json=update,
                    headers={"X-Telegram-Bot-Api-Secret-Token": secret})
    assert r.status_code == 200
    msgs = outbox(client.svc, 5)
    assert msgs and "Привет, Аня" in msgs[0]["text"]
    kb = msgs[0]["reply_markup"]["inline_keyboard"][0][0]
    assert kb["web_app"]["url"] == "https://example.test/"


def test_receipt_must_be_pdf(client):
    svc = client.svc
    secret = svc.config.webhook_secret
    hdr = {"X-Telegram-Bot-Api-Secret-Token": secret}
    post(client, "/api/state", user=5)
    svc.set_buy_rate(ADMIN, "95")
    bid = svc.create_buy(5, amount="5000", rate="9500")
    svc.add_order(ADMIN, "5000", "95")
    svc.accept_offer(5, bid, svc.buy(bid)["order_id"])
    svc.set_requisites(ADMIN, bid, "Сбер 2202 0000 0000 0000")
    svc.mark_paid(5, bid)

    class FakeTg:
        async def call(self, *a, **k):
            return {}

        async def file_head(self, file_id):
            return b"%PDF-1.7" if file_id == "good" else b"\xff\xd8\xff"

    client.app.state.bot.tg = FakeTg()

    def doc(file_id, name="чек.pdf", mime="application/pdf", n=1):
        return {"update_id": n, "message": {"chat": {"type": "private", "id": 5},
                "from": {"id": 5, "first_name": "A"},
                "document": {"file_id": file_id, "file_name": name, "mime_type": mime,
                             "file_size": 1000}}}

    client.post(f"/tg/{svc.config.webhook_secret}", json=doc("x", "a.jpg", "image/jpeg", 10), headers=hdr)
    assert svc.buy(bid)["status"] == "await_receipt"
    client.post(f"/tg/{svc.config.webhook_secret}", json=doc("fake", n=11), headers=hdr)
    assert svc.buy(bid)["status"] == "await_receipt"
    assert any("не настоящий PDF" in t for t in texts(svc, 5))
    client.post(f"/tg/{svc.config.webhook_secret}", json=doc("good", n=12), headers=hdr)
    assert svc.buy(bid)["status"] == "await_address"


# ---------- адрес для пополнения ----------

def test_admin_address_overrides_env_and_survives_clear(client):
    env, new = client.svc.config.deposit_address, make_address(7)
    assert post(client, "/api/admin/address", user=5, body={"address": new}).status_code == 403
    bad = post(client, "/api/admin/address", user=ADMIN, body={"address": "abc"})
    assert bad.status_code == 400
    assert post(client, "/api/state", user=5).json()["cfg"]["address"] == env

    assert post(client, "/api/admin/address", user=ADMIN, body={"address": new}).status_code == 200
    assert post(client, "/api/state", user=5).json()["cfg"]["address"] == new
    assert post(client, "/api/admin/clear", user=ADMIN).status_code == 200
    admin = post(client, "/api/admin/state", user=ADMIN).json()
    assert admin["deposit_address"] == new and admin["deposit_address_saved"]

    # новое приложение на той же базе (перезапуск) берёт адрес из базы, а не из env
    again = create_app(client.svc.config, background=False)
    assert again.state.service.deposit_address() == new


def test_switching_wallet_keeps_earlier_transfers(svc, clock):
    svc.touch_user({"id": 42, "first_name": "A"})
    old, new = svc.deposit_address(), make_address(7)
    asyncio.run(poll_once(svc, lambda **kw: []))
    before = tx(10, now=clock.t)
    svc.set_deposit_address(ADMIN, new)
    clock.advance(60)
    after = tx(11, now=clock.t)
    seen = []

    def fetch(address, **kw):
        seen.append(address)
        return [before, after]

    assert asyncio.run(poll_old(svc, fetch)) == 1           # только отправленный до смены
    assert seen == [old] and svc.user(42)["balance"] == 2 * NANO
    assert svc.db.get("deposit_old") != "[]"                # ещё досматриваем
    clock.advance(OLD_WALLET_GRACE)
    asyncio.run(poll_old(svc, fetch))
    assert svc.db.get("deposit_old") == "[]"
    assert svc.user(42)["balance"] == 2 * NANO
    assert svc.db.get("deposit_lt") is None                 # новый кошелёк с чистого курсора


def test_address_changed_during_request(svc):
    svc.touch_user({"id": 42, "first_name": "A"})

    def fetch(**kw):
        svc.db.put("deposit_address", make_address(7))
        return [tx(10)]

    assert asyncio.run(poll_once(svc, fetch)) == 0
    assert svc.db.get("deposit_lt") is None


def test_admin_settings_override_render_and_can_fall_back(client):
    client.svc.config.min_buy = 30000
    client.svc.config.support_username = "render_help"
    before = post(client, "/api/state", user=5).json()["cfg"]
    assert before["min_buy"] == 30000 and before["support"] == "render_help"

    saved = post(client, "/api/admin/settings", user=ADMIN,
                 body={"min_buy": "700", "support_username": "admin_help"})
    assert saved.status_code == 200
    cfg = post(client, "/api/state", user=5).json()["cfg"]
    assert cfg["min_buy"] == 70000 and cfg["support"] == "admin_help"

    fallback = post(client, "/api/admin/settings", user=ADMIN,
                    body={"min_buy": "", "support_username": ""})
    assert fallback.status_code == 200
    cfg = post(client, "/api/state", user=5).json()["cfg"]
    assert cfg["min_buy"] == 30000 and cfg["support"] == "render_help"


def test_admin_can_close_user_buy_with_reason(client):
    post(client, "/api/state", user=5)
    client.svc.set_buy_rate(ADMIN, "95")
    created = post(client, "/api/buy", user=5, body={"amount": "5000", "rate": "9500"})
    assert created.status_code == 200
    state = post(client, "/api/state", user=5).json()
    bid = state["buy"]["id"]

    denied = post(client, "/api/admin/buy/cancel", user=5,
                  body={"id": bid, "reason": "Проверка"})
    assert denied.status_code == 403
    missing_reason = post(client, "/api/admin/buy/cancel", user=ADMIN, body={"id": bid})
    assert missing_reason.status_code == 400
    closed = post(client, "/api/admin/buy/cancel", user=ADMIN,
                  body={"id": bid, "reason": "Нарушение правил"})
    assert closed.status_code == 200
    assert client.svc.buy(bid)["status"] == "rejected"
    assert "Нарушение правил" in client.svc.buy(bid)["reason"]


def test_limited_admin_can_only_create_orders_and_adjust_balances(client):
    delegated_id = 777001
    target_id = 777002
    added = post(client, "/api/admin/admins/add", user=ADMIN, body={"user": delegated_id})
    assert added.status_code == 200
    assert client.svc.is_admin(delegated_id)
    assert not client.svc.is_owner(delegated_id)

    state = post(client, "/api/admin/state", user=delegated_id)
    assert state.status_code == 200
    assert state.json()["role"] == "admin"
    assert set(state.json()) == {"role", "orders"}

    # Explicitly permitted actions.
    assert post(client, "/api/admin/order", user=delegated_id,
                body={"amount": "5000", "rate": "95"}).status_code == 200
    post(client, "/api/state", user=target_id)
    assert post(client, "/api/admin/balance", user=delegated_id,
                body={"user": target_id, "amount": "1", "note": "test"}).status_code == 200

    # Owner-only settings and management remain forbidden.
    assert post(client, "/api/admin/rate", user=delegated_id, body={"rate": "96"}).status_code == 403
    assert post(client, "/api/admin/settings", user=delegated_id, body={}).status_code == 403
    assert post(client, "/api/admin/admins/add", user=delegated_id,
                body={"user": 777003}).status_code == 403
    assert post(client, "/api/admin/clear", user=delegated_id).status_code == 403

    removed = post(client, "/api/admin/admins/remove", user=ADMIN, body={"user": delegated_id})
    assert removed.status_code == 200
    assert not client.svc.is_admin(delegated_id)
