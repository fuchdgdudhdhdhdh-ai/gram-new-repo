"""HTTP-интерфейс мини-приложения. Каждый запрос подписан Telegram (initData)."""
from __future__ import annotations

import json
import logging
import inspect

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .auth import AuthError, validate_init_data
from .services import Service, UserError
from .services.wallet import DUST
from .ui import esc

log = logging.getLogger("api")
MAX_BODY = 16 * 1024


def _buy_view(s: Service, row) -> dict:
    view = {
        "id": row["id"], "status": row["status"], "want": row["want"],
        "deadline": row["deadline"], "address": row["address"],
        "has_receipt": bool(row["receipt_file"]), "reason": row["reason"],
        "payment_parts": row['payment_parts'], "payment_limit": row['payment_limit'], "payment_part": row['payment_part'],
        "created_at": row["created_at"], "changed_at": row["changed_at"],
    }
    if row["order_id"]:
        order = s.order(row["order_id"])
        _, _, gram = s._deal(row)
        view["order"] = {"id": order["id"], "amount": order["amount"],
                         "rate": order["rate"], "gram": str(gram)}
    if row["status"] in ("await_payment", "await_receipt", "await_address", "review"):
        view["requisites"] = row["requisites"]
    return view


def build_state(s: Service, user_id: int) -> dict:
    me = s.user(user_id)
    rate = s.buy_rate()
    active = s.active_buy(user_id)
    history = s.db.all("SELECT * FROM buys WHERE user_id = ? ORDER BY id DESC LIMIT 6", user_id)
    sells = s.db.all("SELECT * FROM sells WHERE user_id = ? ORDER BY id DESC LIMIT 8", user_id)
    invited = s.db.one("SELECT COUNT(*) c FROM users WHERE referrer_id = ?", user_id)["c"]
    cfg = s.config
    return {
        "now": s.now(),
        "me": {
            "id": me["id"], "name": me["first_name"], "balance": str(me["balance"]),
            "tickets": me["tickets"], "admin": s.is_admin(user_id),
        },
        "cfg": {
            "address": s.deposit_address(), "min_sell": str(cfg.min_sell),
            "min_buy": s.min_buy(), "max_buy": cfg.max_buy,
            "support": s.support_username(), "operators_sleep": s.operators_sleep(), "pay_minutes": cfg.pay_ttl // 60,
            "offer_minutes": cfg.offer_ttl // 60,
        },
        "sell_rate": s.sell_rate(),
        "buy_rate": ({"rate": rate["rate"], "fresh": rate["day"] == s.today()} if rate else None),
        "buy": _buy_view(s, active) if active else None,
        "buys": [_buy_view(s, r) for r in history if not active or r["id"] != active["id"]],
        "sells": [{"id": r["id"], "amount": str(r["amount"]), "payout": r["payout"],
                   "status": r["status"], "reason": r["reason"], "at": r["created_at"]}
                  for r in sells],
        "ref": {"link": s.referral_link(user_id), "invited": invited,
                "per_referral": 10, "tickets": me["tickets"]},
    }


def build_admin(s: Service, owner: bool = False) -> dict:
    db = s.db
    orders = [dict(r) for r in db.all(
        "SELECT id, amount, rate, status FROM orders "
        "WHERE status IN ('open','offered','taken') ORDER BY id DESC LIMIT 30")]
    if not owner:
        return {"role": "admin", "orders": orders}
    rate = s.buy_rate()
    return {
        "role": "owner",
        "admins": s.admin_list(),
        "buy_rate": rate["rate"] if rate else None,
        "buy_rate_day": rate["day"] if rate else None,
        "today": s.today(),
        "deposit_address": s.deposit_address(),
        "deposit_address_saved": s.db.get("deposit_address") is not None,
        "min_buy": s.min_buy(),
        "min_buy_saved": s.db.get("min_buy") is not None,
        "support_username": s.support_username(),
        "support_username_saved": s.db.get("support_username") is not None,
        "operators_sleep": s.operators_sleep(),
        "buys": [{"id": r["id"], "user": r["user_id"], "name": (s.user(r["user_id"]) or {"first_name": ""})["first_name"],
                  "want": r["want"], "status": r["status"], "order_id": r["order_id"]}
                 for r in db.all("SELECT * FROM buys WHERE status NOT IN ('done','cancelled','rejected') ORDER BY id DESC LIMIT 100")],
        "orders": orders,
        "waiting": [{"id": r["id"], "want": r["want"], "user": r["user_id"],
                     "name": (s.user(r["user_id"]) or {"first_name": ""})["first_name"]}
                    for r in db.all("SELECT * FROM buys WHERE status = 'waiting' ORDER BY id")],
        "unassigned": [{"id": r["id"], "amount": str(r["amount"]), "comment": r["comment"],
                        "source": r["source"], "at": r["created_at"]}
                       for r in db.all("SELECT * FROM deposits WHERE user_id IS NULL AND amount >= ? "
                                       "ORDER BY id DESC LIMIT 100", DUST)],
        "stats": {
            "users": db.one("SELECT COUNT(*) FROM users")[0],
            "held": str(db.one("SELECT COALESCE(SUM(balance),0) FROM users")[0]),
            "sells_pending": db.one("SELECT COUNT(*) FROM sells WHERE status='pending'")[0],
            "buys_active": db.one(
                "SELECT COUNT(*) FROM buys WHERE status NOT IN ('done','cancelled','rejected')")[0],
        },
    }


def make_routes(s: Service, token: str, wake, telegram=None) -> list[Route]:
    """wake() будит отправку уведомлений после изменения данных."""

    async def call(request: Request, fn, admin: bool = False, owner: bool = False):
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"error": "Слишком большой запрос"}, 413)
        try:
            auth = validate_init_data(request.headers.get("x-init-data", ""), token)
        except AuthError:
            return JSONResponse(
                {"error": "Откройте приложение из Telegram: нажмите кнопку в чате с ботом"}, 401)
        user = auth["user"]
        user_id = int(user["id"])
        try:
            body = json.loads(await request.body() or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "Некорректный запрос"}, 400)
        try:
            s.touch_user(user, auth["start_param"])
            if owner and not s.is_owner(user_id):
                return JSONResponse({"error": "Нет доступа"}, 403)
            if admin and not s.is_admin(user_id):
                return JSONResponse({"error": "Нет доступа"}, 403)
            result = fn(user_id, body)
            if inspect.isawaitable(result):
                result = await result
            return JSONResponse(result if result is not None else {"ok": True})
        except UserError as e:
            return JSONResponse({"error": str(e)}, 400)
        except Exception:                       # noqa: BLE001
            log.exception("Ошибка в запросе %s", request.url.path)
            return JSONResponse({"error": "Что-то пошло не так. Попробуйте ещё раз"}, 500)
        finally:
            wake()

    def route(path: str, fn, admin: bool = False, owner: bool = False) -> Route:
        async def endpoint(request: Request):
            return await call(request, fn, admin, owner)
        return Route(path, endpoint, methods=["POST"])

    def num(body: dict, name: str) -> int:
        try:
            return int(body[name])
        except (KeyError, TypeError, ValueError):
            raise UserError("Обновите приложение и попробуйте ещё раз") from None

    def state(uid, body):
        return build_state(s, uid)

    async def support_state(uid, body):
        rows = s.db.all("SELECT sender, text, created_at FROM support_messages WHERE user_id = ? ORDER BY id DESC LIMIT 100", uid)
        return {"messages": [dict(r) for r in reversed(rows)],
                "enabled": bool(s.config.support_forum_chat_id)}

    async def support_send(uid, body):
        message = str(body.get("text") or "").strip()
        if not message or len(message) > 1000:
            raise UserError("Сообщение должно содержать от 1 до 1000 символов")
        category = str(body.get("category") or "Другое").strip()
        if category not in ("Покупка", "Продажа", "Рефералы", "Другое"):
            category = "Другое"
        order_id = str(body.get("order_id") or "").strip()
        if order_id and (not order_id.isascii() or not order_id.isdigit() or len(order_id) > 12):
            raise UserError("Проверьте номер заявки")
        text = f"Тема: {category}"
        if order_id:
            text += f"\nЗаявка №{order_id}"
        text += f"\n\n{message}"
        chat_id = s.config.support_forum_chat_id
        if not chat_id or telegram is None:
            raise UserError("Чат поддержки пока не настроен")
        topic = s.db.one("SELECT thread_id FROM support_topics WHERE user_id = ?", uid)
        if not topic:
            user = s.user(uid)
            title = ((("@" + user["username"]) if user and user["username"] else
                      (user["first_name"] if user else "Клиент")) + f" · {uid}")[:128]
            created = await telegram.call("createForumTopic", {"chat_id": chat_id, "name": title})
            thread_id = int(created["message_thread_id"])
            buys = s.db.all("SELECT id, want, status FROM buys WHERE user_id = ? AND status NOT IN ('done','cancelled','rejected') ORDER BY id", uid)
            deals = ", ".join(f"№{r['id']} — {r['want']/100:.2f} ₽ ({r['status']})" for r in buys) or "нет"
            intro = (f"Клиент: {esc(title)}\nTelegram ID: <code>{uid}</code>\n"
                     f"Баланс: <b>{(user['balance'] if user else 0)/1_000_000_000:.4f} GRAM</b>\n"
                     f"Открытые сделки: {deals}")
            await telegram.call("sendMessage", {"chat_id": chat_id, "message_thread_id": thread_id,
                                                "text": intro, "parse_mode": "HTML"})
            s.db.run("INSERT INTO support_topics(user_id, thread_id, created_at) VALUES (?, ?, ?)",
                     uid, thread_id, s.now())
        else:
            thread_id = int(topic["thread_id"])
        await telegram.call("sendMessage", {"chat_id": chat_id, "message_thread_id": thread_id,
                                            "text": text})
        s.db.run("INSERT INTO support_messages(user_id, sender, text, created_at) VALUES (?, 'user', ?, ?)",
                 uid, text, s.now())
        return {"ok": True}

    def sell(uid, body):
        s.create_sell(uid, amount=body.get("amount"), phone=body.get("phone"),
                      bank=body.get("bank"), name=body.get("name"),
                      rate=body.get("rate"), key=body.get("key"))

    def buy(uid, body):
        s.create_buy(uid, amount=body.get("amount"), rate=body.get("rate"),
                     payment_parts=body.get('payment_parts', 1))

    def adjust(uid, body):
        s.adjust_balance(uid, num(body, "user"), body.get("amount"), body.get("note", ""))

    def admin_state(uid, body):
        return build_admin(s, s.is_owner(uid))

    def admin_add(uid, body):
        s.add_admin(uid, body.get("user"))
        return build_admin(s, True)

    def admin_remove(uid, body):
        s.remove_admin(uid, body.get("user"))
        return build_admin(s, True)

    def admin_cancel_buy(uid, body):
        reason = str(body.get("reason") or "").strip()
        if not reason:
            raise UserError("Укажите причину удаления заявки")
        s.reject_buy(uid, num(body, "id"), reason)
        return build_admin(s)

    def admin_operators(uid, body):
        sleep = body.get("sleep")
        if not isinstance(sleep, bool):
            raise UserError("Выберите, закрыть или открыть бота")
        s.db.put("operators_sleep", "1" if sleep else "0")
        if not sleep:
            s.match()
        return build_admin(s)

    def admin_settings(uid, body):
        from .money import parse_rub
        import re
        minimum = str(body.get("min_buy") or "").strip()
        support = str(body.get("support_username") or "").strip().lstrip("@")
        if minimum:
            try:
                amount = parse_rub(minimum)
            except ValueError as e:
                raise UserError(f"Минимальная сумма: {e}") from None
            if amount <= 0:
                raise UserError("Минимальная сумма должна быть больше нуля")
            s.db.put("min_buy", amount)
        else:
            s.db.run("DELETE FROM settings WHERE key = 'min_buy'")
        if support:
            if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", support):
                raise UserError("Username поддержки должен содержать 5–32 латинских символа, цифры или _")
            s.db.put("support_username", support)
        else:
            s.db.run("DELETE FROM settings WHERE key = 'support_username'")
        return build_admin(s)

    def clear_database(uid, body):
        s.db.clear_except_balances_and_active_orders()
        return build_admin(s)

    return [
        route("/api/state", state),
        route("/api/support/state", support_state),
        route("/api/support/send", support_send),
        route("/api/sell", sell),
        route("/api/buy", buy),
        route("/api/buy/cancel", lambda u, b: s.cancel_buy(u, num(b, "id"))),
        route("/api/buy/accept", lambda u, b: s.accept_offer(u, num(b, "id"), num(b, "order"))),
        route("/api/buy/decline", lambda u, b: s.decline_offer(u, num(b, "id"), num(b, "order"), bool(b.get("remove_buy", False)))),
        route("/api/buy/paid", lambda u, b: s.mark_paid(u, num(b, "id"))),
        route("/api/buy/address", lambda u, b: s.set_address(u, num(b, "id"), b.get("address"))),
        route("/api/admin/state", admin_state, admin=True),
        route("/api/admin/admins/add", admin_add, owner=True),
        route("/api/admin/admins/remove", admin_remove, owner=True),
        route("/api/admin/address",
              lambda u, b: {"address": s.set_deposit_address(u, b.get("address"))}, owner=True),
        route("/api/admin/settings", admin_settings, owner=True),
        route("/api/admin/operators", admin_operators, owner=True),
        route("/api/admin/buy/cancel", admin_cancel_buy, owner=True),
        route("/api/admin/clear", clear_database, owner=True),
        route("/api/admin/rate", lambda u, b: s.set_buy_rate(u, b.get("rate")), owner=True),
        route("/api/admin/sellrate", lambda u, b: s.set_sell_rate(u, b.get("rate")), owner=True),
        route("/api/admin/order", lambda u, b: s.add_order(u, b.get("amount"), b.get("rate")), admin=True),
        route("/api/admin/order/cancel", lambda u, b: s.cancel_order(u, num(b, "id")), owner=True),
        route("/api/admin/order/offer",
              lambda u, b: s.offer_manually(u, num(b, "order"), num(b, "buy")), admin=True),
        route("/api/admin/deposit/assign",
              lambda u, b: s.assign_deposit(u, num(b, "id"), num(b, "user")), owner=True),
        route("/api/admin/balance", adjust, admin=True),
    ]
