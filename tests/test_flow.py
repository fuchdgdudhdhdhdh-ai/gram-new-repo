import pytest

from app.money import NANO, fmt_gram, fmt_rub, gram_for_rub, parse_gram, parse_rub, payout_kop
from app.services import UserError
from app.ton import Incoming
from conftest import ADMIN, fund, new_user, outbox, texts

SELL = dict(phone="8 912 345-67-89", bank="Т-Банк", name="Иван Петров", rate="8000")


# ---------- деньги ----------

def test_money_parsing_and_format():
    assert parse_rub("95,5") == 9550
    assert parse_gram("1.5") == 1_500_000_000
    assert fmt_rub(8000) == "80"
    assert fmt_rub(9550) == "95,50"
    assert fmt_gram(1_234_567_890_000) == "1 234,5678"
    assert payout_kop(NANO * 10, 8000) == 80000          # 10 GRAM * 80 ₽
    assert gram_for_rub(100_000, 9550) == 10_471_200_000
    for bad in ("", "abc", "-5", "0", "1e3", "1,2,3", "0.0000000001"):
        with pytest.raises(ValueError):
            parse_gram(bad)


def test_gram_for_rub_rounds_down():
    # 1000 ₽ / 95 ₽ = 10,526315789...
    assert gram_for_rub(100_000, 9500) == 10_526_300_000


# ---------- рефералы ----------

def test_referral_counts_once_and_not_self(svc):
    a = new_user(svc, 1)
    new_user(svc, 2, "ref_1")
    assert svc.user(a)["tickets"] == 10
    new_user(svc, 2, "ref_1")            # повторный вход — не засчитывается
    new_user(svc, 3, "ref_3")            # сам себя
    new_user(svc, 4, "ref_999")          # несуществующий
    assert svc.user(1)["tickets"] == 10
    assert svc.user(3)["referrer_id"] is None
    new_user(svc, 5, "ref_1")
    assert svc.user(1)["tickets"] == 20
    assert any("билет" in t for t in texts(svc, 1))
    assert svc.referral_link(1) == "https://t.me/gram_bot?start=ref_1"


# ---------- пополнения ----------

def test_deposit_by_comment_and_idempotent(svc):
    u = new_user(svc, 42)
    tx = Incoming("h1", 1, "EQ", 3 * NANO, "42")
    assert svc.add_deposit(tx) is True
    assert svc.add_deposit(tx) is False
    assert svc.user(u)["balance"] == 3 * NANO
    assert svc.user(u)["total_in"] == 3 * NANO


def test_deposit_unknown_comment_goes_to_admins_and_can_be_assigned(svc):
    u = new_user(svc, 42)
    svc.add_deposit(Incoming("h2", 2, "EQx", 5 * NANO, "привет"))
    assert svc.user(u)["balance"] == 0
    assert any("без понятного комментария" in t for t in texts(svc, ADMIN))
    dep = svc.db.one("SELECT id FROM deposits")["id"]
    svc.assign_deposit(ADMIN, dep, 42)
    assert svc.user(42)["balance"] == 5 * NANO
    with pytest.raises(UserError):
        svc.assign_deposit(ADMIN, dep, 42)   # второй раз нельзя
    assert svc.user(42)["balance"] == 5 * NANO


# ---------- продажа ----------

def test_sell_happy_path(svc):
    u = new_user(svc, 7)
    fund(svc, u, 10 * NANO)
    sid = svc.create_sell(u, amount="10", key="client-key-1", **SELL)
    assert svc.user(u)["balance"] == 0
    s = svc.db.one("SELECT * FROM sells WHERE id = ?", sid)
    assert s["payout"] == 80000 and s["phone"] == "+79123456789"
    assert any("Продажа" in t and "800" in t for t in texts(svc, ADMIN))
    svc.sell_paid(ADMIN, sid)
    assert any("Отправили" in t for t in texts(svc, u))
    with pytest.raises(UserError):
        svc.sell_paid(ADMIN, sid)             # повторно нельзя
    with pytest.raises(UserError):
        svc.sell_reject(ADMIN, sid)


def test_sell_double_click_creates_one(svc):
    u = new_user(svc, 7)
    fund(svc, u, 10 * NANO)
    a = svc.create_sell(u, amount="4", key="same-key-123", **SELL)
    b = svc.create_sell(u, amount="4", key="same-key-123", **SELL)
    assert a == b
    assert svc.db.one("SELECT COUNT(*) FROM sells")[0] == 1
    assert svc.user(u)["balance"] == 6 * NANO


def test_sell_reject_refunds(svc):
    u = new_user(svc, 7)
    fund(svc, u, 10 * NANO)
    sid = svc.create_sell(u, amount="10", key="k-reject-1", **SELL)
    svc.sell_reject(ADMIN, sid, "не прошёл платёж")
    assert svc.user(u)["balance"] == 10 * NANO
    assert any("не прошёл платёж" in t for t in texts(svc, u))


def test_sell_validation(svc):
    u = new_user(svc, 7)
    fund(svc, u, 2 * NANO)
    with pytest.raises(UserError, match="Недостаточно"):
        svc.create_sell(u, amount="3", key="k-too-much-1", **SELL)
    with pytest.raises(UserError, match="Курс изменился"):
        svc.create_sell(u, amount="1", key="k-rate-12", **{**SELL, "rate": "9000"})
    with pytest.raises(UserError, match="телефон"):
        svc.create_sell(u, amount="1", key="k-phone-12", **{**SELL, "phone": "12"})
    with pytest.raises(UserError, match="Минимум"):
        svc.create_sell(u, amount="0.5", key="k-min-1234", **SELL)
    assert svc.user(u)["balance"] == 2 * NANO


# ---------- покупка ----------

def start_buy(svc, uid=11, want="5000"):
    new_user(svc, uid)
    svc.set_buy_rate(ADMIN, "95")
    return svc.create_buy(uid, amount=want, rate="9500")


def test_rate_falls_back_to_yesterday(svc, clock):
    svc.set_buy_rate(ADMIN, "95")
    clock.advance(86400)
    r = svc.buy_rate()
    assert r["rate"] == 9500 and r["day"] != svc.today()


def test_buy_requires_fresh_rate_value(svc):
    new_user(svc, 11)
    with pytest.raises(UserError, match="Курс ещё не установлен"):
        svc.create_buy(11, amount="5000", rate="9500")
    svc.set_buy_rate(ADMIN, "95")
    with pytest.raises(UserError, match="Курс обновился"):
        svc.create_buy(11, amount="5000", rate="9000")


def test_full_buy_flow(svc):
    buy = start_buy(svc)
    assert svc.buy(buy)["status"] == "waiting"
    assert any("Заявка на покупку" in t for t in texts(svc, ADMIN))

    svc.add_order(ADMIN, "5000", "95")             # сумма и курс; GRAM считается сам
    row = svc.buy(buy)
    assert row["status"] == "offered"
    offer = [t for t in texts(svc, 11) if "ордер" in t.lower()][-1]
    assert "52,6315" in offer and "5 000" in offer       # 5000/95 = 52,6315…

    svc.accept_offer(11, buy, row["order_id"])
    assert svc.buy(buy)["status"] == "await_requisites"
    assert any("нужны реквизиты" in t for t in texts(svc, ADMIN))

    svc.set_requisites(ADMIN, buy, "Сбер 2202 0000 0000 0000, Анна К.")
    assert svc.buy(buy)["status"] == "await_payment"
    assert any("Переведите ровно" in t for t in texts(svc, 11))

    svc.mark_paid(11, buy)
    assert svc.buy(buy)["status"] == "await_receipt"
    assert svc.can_send_receipt(11)

    assert svc.submit_receipt(11, "FILE1") == "await_address"
    docs = outbox(svc, ADMIN, "sendDocument")
    assert docs and docs[-1]["document"] == "FILE1"

    addr = svc.check_address(__import__("conftest").make_address(5))
    svc.set_address(11, buy, addr)
    assert svc.buy(buy)["status"] == "review"
    assert any("проверьте оплату и отправьте GRAM" in t for t in texts(svc, ADMIN))

    svc.complete_buy(ADMIN, buy)
    assert svc.buy(buy)["status"] == "done"
    assert svc.order(row["order_id"])["status"] == "done"
    assert any("Отправили" in t and "52,6315" in t for t in texts(svc, 11))
    assert svc.active_buy(11) is None


def test_order_waits_for_buyer_and_match_rule(svc):
    new_user(svc, 11)
    svc.set_buy_rate(ADMIN, "95")
    svc.add_order(ADMIN, "5000", "95")
    assert svc.order(1)["status"] == "open"           # заявок ещё нет
    svc.create_buy(11, amount="3000", rate="9500")    # хочет меньше ордера
    assert svc.order(1)["status"] == "open"
    svc.cancel_buy(11, svc.active_buy(11)["id"])
    svc.create_buy(11, amount="5000", rate="9500")
    assert svc.order(1)["status"] == "offered"


def test_decline_does_not_reoffer_same_order_to_same_user(svc):
    buy = start_buy(svc)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.decline_offer(11, buy, oid)
    assert svc.buy(buy)["status"] == "waiting"
    assert svc.order(oid)["status"] == "open"
    svc.match()
    assert svc.buy(buy)["status"] == "waiting"         # тот же ордер ему не возвращается
    other = new_user(svc, 12)
    svc.create_buy(other, amount="9000", rate="9500")
    assert svc.active_buy(12)["order_id"] == oid       # а другому — предлагается


def test_one_active_buy_and_state_guards(svc):
    buy = start_buy(svc)
    with pytest.raises(UserError, match="уже есть"):
        svc.create_buy(11, amount="1000", rate="9500")
    with pytest.raises(UserError):
        svc.mark_paid(11, buy)                        # рано: нет ордера
    with pytest.raises(UserError):
        svc.set_requisites(ADMIN, buy, "что-то там 123")
    other = new_user(svc, 12)
    with pytest.raises(UserError):
        svc.cancel_buy(other, buy)                    # чужая заявка


def test_offer_expires_and_goes_back(svc, clock):
    buy = start_buy(svc)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    clock.advance(svc.config.offer_ttl + 1)
    svc.tick()
    assert svc.buy(buy)["status"] == "waiting"
    assert svc.order(oid)["status"] == "open"
    with pytest.raises(UserError):
        svc.accept_offer(11, buy, oid)


def test_requisites_timeout_cancels_and_frees_order(svc, clock):
    buy = start_buy(svc)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.accept_offer(11, buy, oid)
    clock.advance(130)
    svc.tick()
    assert any("всё ещё ждёт реквизиты" in t for t in texts(svc, ADMIN))
    clock.advance(svc.config.requisites_ttl)
    svc.tick()
    assert svc.buy(buy)["status"] == "cancelled"
    assert svc.order(oid)["status"] == "open"


def test_admin_reject_after_payment_keeps_order_closed(svc):
    buy = start_buy(svc)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.accept_offer(11, buy, oid)
    svc.set_requisites(ADMIN, buy, "Сбер 2202 0000 0000 0000")
    svc.mark_paid(11, buy)
    svc.reject_buy(ADMIN, buy, "чек не совпал")
    assert svc.order(oid)["status"] == "cancelled"
    assert any("чек не совпал" in t for t in texts(svc, 11))


def test_cannot_cancel_after_payment_by_user(svc):
    buy = start_buy(svc)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.accept_offer(11, buy, oid)
    svc.set_requisites(ADMIN, buy, "Сбер 2202 0000 0000 0000")
    svc.mark_paid(11, buy)
    with pytest.raises(UserError):
        svc.cancel_buy(11, buy)


def test_address_rules(svc, cfg):
    with pytest.raises(UserError):
        svc.check_address("не адрес")
    with pytest.raises(UserError, match="наш адрес"):
        svc.check_address(cfg.deposit_address)
    bad = __import__("conftest").make_address(5)
    bad = bad[:-3] + ("AAA" if not bad.endswith("AAA") else "BBB")
    with pytest.raises(UserError):
        svc.check_address(bad)


def test_morning_rate_reminder(svc, clock):
    clock.t = 1_800_000_000 - (1_800_000_000 % 86400) + 2 * 3600   # 05:00 МСК
    svc.tick()
    assert not any("введите курс" in t.lower() for t in texts(svc, ADMIN))
    clock.advance(3600 + 5)                                        # 06:00
    svc.tick()
    svc.tick()
    asks = [t for t in texts(svc, ADMIN) if "введите курс" in t.lower()]
    assert len(asks) == 1


def test_sell_reminder_after_30_min(svc, clock):
    u = new_user(svc, 7)
    fund(svc, u, 10 * NANO)
    svc.create_sell(u, amount="10", key="k-remind-1", **SELL)
    clock.advance(31 * 60)
    svc.tick()
    svc.tick()
    assert len([t for t in texts(svc, ADMIN) if "Ждёт выплаты" in t]) == 1


# ---------- правки по итогам аудита ----------

def _to_payment(svc, uid=11):
    buy = start_buy(svc, uid)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.accept_offer(uid, buy, oid)
    svc.set_requisites(ADMIN, buy, "Сбер 2202 0000 0000 0000")
    return buy, oid


def test_user_cancel_after_requisites_keeps_order_away_from_others(svc):
    buy, oid = _to_payment(svc)
    other = new_user(svc, 12)
    svc.create_buy(other, amount="9000", rate="9500")
    svc.cancel_buy(11, buy)                         # мог уже перевести деньги
    assert svc.order(oid)["status"] == "cancelled"
    assert svc.active_buy(12)["status"] == "waiting"  # ордер второму не ушёл
    assert any("Реквизиты уже были выданы" in t for t in texts(svc, ADMIN))


def test_admin_reject_in_payment_does_not_reopen_order(svc):
    buy, oid = _to_payment(svc)
    svc.reject_buy(ADMIN, buy, "передумали")
    assert svc.order(oid)["status"] == "cancelled"


def test_same_receipt_cannot_be_reused(svc):
    buy, oid = _to_payment(svc)
    svc.mark_paid(11, buy)
    svc.submit_receipt(11, "F1", "UNIQ-1")
    svc.reject_buy(ADMIN, buy)                      # освобождаем клиента для второй заявки
    svc.add_order(ADMIN, "6000", "95")
    svc.create_buy(11, amount="6000", rate="9500")
    second = svc.active_buy(11)["id"]
    svc.accept_offer(11, second, svc.active_buy(11)["order_id"])
    svc.set_requisites(ADMIN, second, "Сбер 2202 0000 0000 0000")
    svc.mark_paid(11, second)
    with pytest.raises(UserError, match="уже использован"):
        svc.submit_receipt(11, "F2", "UNIQ-1")
    assert svc.buy(second)["status"] == "await_receipt"
    assert any("который уже был" in t for t in texts(svc, ADMIN))
    assert svc.submit_receipt(11, "F3", "UNIQ-2") == "await_address"



def test_buy_three_installments_require_three_receipts(svc):
    new_user(svc, 21)
    svc.set_buy_rate(ADMIN, "95")
    buy = svc.create_buy(21, amount="5000", rate="9500", payment_parts=3)
    svc.add_order(ADMIN, "5000", "95")
    oid = svc.buy(buy)["order_id"]
    svc.accept_offer(21, buy, oid)
    svc.set_requisites(ADMIN, buy, "Сбер 2202 0000 0000 0000")
    row = svc.buy(buy)
    assert svc._payment_amount(row) == 166666
    svc.mark_paid(21, buy)
    assert svc.submit_receipt(21, "PART1", "PART-UID-1") == "await_payment"
    row = svc.buy(buy)
    assert row["payment_part"] == 2 and svc._payment_amount(row) == 166666
    svc.mark_paid(21, buy)
    assert svc.submit_receipt(21, "PART2", "PART-UID-2") == "await_payment"
    row = svc.buy(buy)
    assert row["payment_part"] == 3 and svc._payment_amount(row) == 166668
    svc.mark_paid(21, buy)
    assert svc.submit_receipt(21, "PART3", "PART-UID-3") == "await_address"
    assert len(outbox(svc, ADMIN, "sendDocument")) == 3
    assert svc.buy(buy)["payment_parts"] == 3


def test_admin_can_cancel_taken_order_and_warn_about_payment(svc):
    buy, oid = _to_payment(svc, 22)
    svc.cancel_order(ADMIN, oid)
    assert svc.order(oid)["status"] == "cancelled"
    assert svc.buy(buy)["status"] == "rejected"
    assert any("Реквизиты уже были выданы" in t for t in texts(svc, ADMIN))
    assert any("отменён администратором" in t for t in texts(svc, 22))

def test_exotic_referral_param_does_not_crash(svc):
    new_user(svc, 1)
    for param in ("ref_²", "ref_١", "ref_", "ref_" + "9" * 40, "ref_1\n", "REF_1"):
        new_user(svc, 100 + len(param), param)      # не должно бросать исключений
    assert svc.user(1)["tickets"] == 0


def test_huge_amounts_are_rejected_cleanly(svc):
    u = new_user(svc, 5)
    with pytest.raises(UserError, match="большое"):
        svc.adjust_balance(ADMIN, u, "10000000000")
    with pytest.raises(UserError):
        svc.adjust_balance(ADMIN, u, "١٢٣")
    with pytest.raises(UserError):
        svc.add_order(ADMIN, "999999999999", "95")  # даёт слишком большую сумму
    assert svc.user(u)["balance"] == 0


def test_deposit_comment_must_be_exact_id(svc):
    u = new_user(svc, 7)
    svc.add_deposit(Incoming("z1", 1, "EQ", NANO, "0007"))
    svc.add_deposit(Incoming("z2", 2, "EQ", NANO, " 7 "))     # пробелы по краям обрезаются
    assert svc.user(u)["balance"] == NANO
    assert svc.db.one("SELECT COUNT(*) FROM deposits WHERE user_id IS NULL")[0] == 1


def test_resend_pending_restores_lost_cards(svc):
    u = new_user(svc, 7)
    fund(svc, u, 10 * NANO)
    svc.create_sell(u, amount="10", key="k-resend-1", **SELL)
    buy, _ = _to_payment(svc, 11)
    svc.mark_paid(11, buy)
    svc.submit_receipt(11, "F", "U1")
    svc.set_address(11, buy, __import__("conftest").make_address(5))
    svc.db.run("DELETE FROM outbox")
    assert svc.resend_pending(ADMIN) == 2
    sent = texts(svc, ADMIN)
    assert any("Продажа" in t for t in sent) and any("проверьте оплату" in t for t in sent)
    markups = [m.get("reply_markup") for m in outbox(svc, ADMIN)]
    assert all(markups)


def test_declining_offer_can_keep_buy_request_active(svc):
    buy_id = start_buy(svc, 41)
    svc.add_order(ADMIN, "5000", "95")
    order_id = svc.buy(buy_id)["order_id"]
    svc.decline_offer(41, buy_id, order_id, remove_buy=False)
    assert svc.buy(buy_id)["status"] == "waiting"
    assert svc.order(order_id)["status"] == "open"
    assert svc.db.one("SELECT 1 FROM declined WHERE user_id = ? AND order_id = ?", 41, order_id)


def test_declining_offer_can_also_remove_buy_request(svc):
    buy_id = start_buy(svc, 42)
    svc.add_order(ADMIN, "5000", "95")
    order_id = svc.buy(buy_id)["order_id"]
    svc.decline_offer(42, buy_id, order_id, remove_buy=True)
    assert svc.buy(buy_id)["status"] == "cancelled"
    assert svc.order(order_id)["status"] == "open"
    assert "удалил заявку" in svc.buy(buy_id)["reason"]


@pytest.mark.parametrize(
    ("attachment_type", "method", "field"),
    [("pdf", "sendDocument", "document"), ("photo", "sendPhoto", "photo")],
)
def test_sell_paid_forwards_admin_attachment_to_user(svc, attachment_type, method, field):
    user = new_user(svc, 77)
    fund(svc, user, 10 * NANO)
    sell_id = svc.create_sell(user, amount="10", key="attachment-test-key", **SELL)

    svc.sell_paid(ADMIN, sell_id, attachment_type, "TELEGRAM_FILE_ID")

    messages = outbox(svc, user, method)
    assert len(messages) == 1
    assert messages[0][field] == "TELEGRAM_FILE_ID"
    assert "Отправили" in messages[0]["caption"]
    assert svc.db.one("SELECT status FROM sells WHERE id = ?", sell_id)["status"] == "paid"


def test_sell_paid_without_attachment_stays_text_message(svc):
    user = new_user(svc, 78)
    fund(svc, user, 10 * NANO)
    sell_id = svc.create_sell(user, amount="10", key="no-attachment-key", **SELL)

    svc.sell_paid(ADMIN, sell_id)

    assert any("Отправили" in message for message in texts(svc, user))
    assert not outbox(svc, user, "sendDocument")
    assert not outbox(svc, user, "sendPhoto")



def test_support_admin_message_can_be_replied_to_from_bot(svc):
    import asyncio
    from app.bot import Bot

    class FakeTelegram:
        def __init__(self):
            self.calls = []

        async def call(self, method, params):
            self.calls.append((method, params))
            return {}

    svc.config.support_forum_chat_id = -100123
    new_user(svc, 88)
    svc.db.run(
        "INSERT INTO support_topics(user_id, thread_id, created_at) VALUES (?, ?, ?)",
        88, 456, svc.now(),
    )
    telegram = FakeTelegram()
    bot = Bot(svc, telegram)

    asyncio.run(bot._support_admin_reply({
        "from": {"id": ADMIN},
        "message_thread_id": 456,
        "text": "Подскажите, пожалуйста",
    }))

    sent = outbox(svc, 88)[-1]
    assert sent["reply_markup"]["force_reply"] is True

    asyncio.run(bot._message({
        "chat": {"id": 88, "type": "private"},
        "from": {"id": 88, "first_name": "U88"},
        "text": "Спасибо, понял",
        "reply_to_message": {"text": "💬 Поддержка:\\nПодскажите, пожалуйста"},
    }))

    assert telegram.calls == [("sendMessage", {
        "chat_id": -100123, "message_thread_id": 456, "text": "Спасибо, понял",
    })]
    saved = svc.db.all(
        "SELECT sender, text FROM support_messages WHERE user_id = ? ORDER BY id", 88
    )
    assert [(r["sender"], r["text"]) for r in saved] == [
        ("admin", "Подскажите, пожалуйста"), ("user", "Спасибо, понял"),
    ]
    assert "отправлен" in texts(svc, 88)[-1].lower()
