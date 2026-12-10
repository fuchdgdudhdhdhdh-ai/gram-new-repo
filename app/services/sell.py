"""Продажа GRAM: пользователь отдаёт GRAM с баланса, админ переводит рубли."""
from __future__ import annotations

import re

from ..money import fmt_gram, fmt_rub, parse_gram, payout_kop
from ..ui import app_button, esc, kb_sell, keyboard
from .base import UserError
from .wallet import WalletMixin

MAX_PENDING = 3


def clean_phone(raw: str) -> str:
    raw = str(raw or "").strip()
    if not re.fullmatch(r"\+?[\d\s()-]{10,22}", raw):
        raise UserError("Проверьте номер телефона")
    digits = re.sub(r"\D", "", raw)
    if not 10 <= len(digits) <= 15:
        raise UserError("Проверьте номер телефона")
    if len(digits) == 11 and digits[0] == "8" and not raw.startswith("+"):
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits[0] == "9":
        digits = "7" + digits
    return "+" + digits


def clean_line(raw, label: str, limit: int) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) < 2:
        raise UserError(f"Заполните поле «{label}»")
    if len(text) > limit:
        raise UserError(f"Поле «{label}» слишком длинное")
    return text


class SellMixin(WalletMixin):
    def create_sell(self, user_id: int, *, amount, phone, bank, name, rate, key) -> int:
        key = str(key or "")[:64]
        if len(key) < 8:
            raise UserError("Обновите приложение и попробуйте ещё раз")
        with self.db.tx():
            # повторное нажатие кнопки не создаёт вторую заявку
            same = self.db.one(
                "SELECT id FROM sells WHERE user_id = ? AND client_key = ?", user_id, key
            )
            if same:
                return same["id"]
            try:
                nano = parse_gram(amount)
            except ValueError as e:
                raise UserError(str(e)) from None
            current = self.sell_rate()
            if str(rate) != str(current):
                raise UserError("Курс изменился. Проверьте новую сумму и отправьте ещё раз")
            if nano < self.config.min_sell:
                raise UserError(f"Минимум для продажи — {fmt_gram(self.config.min_sell)} GRAM")
            payout = payout_kop(nano, current)
            if payout < 100:
                raise UserError("Слишком маленькая сумма")
            phone = clean_phone(phone)
            bank = clean_line(bank, "Банк", 60)
            name = clean_line(name, "Имя получателя", 80)
            pending = self.db.one(
                "SELECT COUNT(*) c FROM sells WHERE user_id = ? AND status = 'pending'", user_id
            )["c"]
            if pending >= MAX_PENDING:
                raise UserError("Дождитесь выплаты по предыдущим заявкам")
            if self.user(user_id)["balance"] < nano:
                raise UserError("Недостаточно GRAM на балансе")
            sell_id = self.db.run(
                "INSERT INTO sells(user_id, amount, rate, payout, phone, bank, name, client_key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                user_id, nano, current, payout, phone, bank, name, key, self.now(),
            ).lastrowid
            self._change_balance(user_id, -nano, "sell", sell_id)
            self.notify_admins(self._sell_card(sell_id), kb_sell(sell_id))
            sleep_note = ("\n\nВсе операторы бота спят. Вывод средств будет произведён, "
                          "когда бот откроется.") if self.operators_sleep() else ""
            self.notify_user(
                user_id,
                f"🧾 Заявка на продажу №{sell_id} принята.\n"
                f"{fmt_gram(nano, 9)} GRAM за <b>{fmt_rub(payout)} ₽</b>.\n"
                "Мы сообщим, как только отправим деньги." + sleep_note,
                tab="sell",
            )
        return sell_id

    def _sell_card(self, sell_id: int) -> str:
        s = self.db.one("SELECT * FROM sells WHERE id = ?", sell_id)
        return (
            f"💸 <b>Продажа №{sell_id}</b>: нужно выплатить <b>{fmt_rub(s['payout'])} ₽</b>\n"
            f"{fmt_gram(s['amount'], 9)} GRAM по {fmt_rub(s['rate'])} ₽\n\n"
            f"Телефон: <code>{esc(s['phone'])}</code>\n"
            f"Банк: <b>{esc(s['bank'])}</b>\n"
            f"Получатель: <b>{esc(s['name'])}</b>\n\n"
            f"Клиент: {self.label(s['user_id'])}"
        )

    def _close_sell(self, sell_id: int, admin_id: int, status: str, reason: str = ""):
        cur = self.db.run(
            "UPDATE sells SET status = ?, reason = ?, closed_at = ?, closed_by = ? "
            "WHERE id = ? AND status = 'pending'",
            status, reason, self.now(), admin_id, sell_id,
        )
        if cur.rowcount != 1:
            raise UserError("Заявка уже закрыта")
        return self.db.one("SELECT * FROM sells WHERE id = ?", sell_id)

    def sell_paid(self, admin_id: int, sell_id: int, attachment_type: str = "",
                  file_id: str = "") -> None:
        if attachment_type not in ("", "pdf", "photo"):
            raise UserError("Неизвестный тип подтверждения перевода")
        if bool(attachment_type) != bool(file_id):
            raise UserError("Не удалось получить файл. Попробуйте ещё раз")
        if self.operators_sleep():
            raise UserError("Операторы спят. Выплаты будут доступны после открытия бота.")
        with self.db.tx():
            s = self._close_sell(sell_id, admin_id, "paid")
            message = (
                f"✅ Отправили <b>{fmt_rub(s['payout'])} ₽</b> по заявке №{sell_id}.\n"
                f"Банк: {esc(s['bank'])}, получатель: {esc(s['name'])}.\n"
                "Проверьте поступление."
            )
            if attachment_type:
                method = "sendDocument" if attachment_type == "pdf" else "sendPhoto"
                field = "document" if attachment_type == "pdf" else "photo"
                self.send(
                    s["user_id"], message,
                    keyboard(app_button(self.config.public_url, tab="sell")),
                    method=method, **{field: file_id},
                )
            else:
                self.notify_user(s["user_id"], message, tab="sell")
            self.notify_admins(
                f"✅ Продажа №{sell_id} выплачена ({fmt_rub(s['payout'])} ₽). "
                f"Отметил: {self.label(admin_id)}"
            )

    def sell_reject(self, admin_id: int, sell_id: int, reason: str = "") -> None:
        if self.operators_sleep():
            raise UserError("Операторы спят. Обрабатывать заявки можно будет после открытия бота.")
        reason = (reason or "").strip()[:300]
        with self.db.tx():
            s = self._close_sell(sell_id, admin_id, "rejected", reason)
            self._change_balance(s["user_id"], s["amount"], "sell_refund", sell_id)
            why = f"\nПричина: {esc(reason)}" if reason else ""
            self.notify_user(
                s["user_id"],
                f"Заявка на продажу №{sell_id} отклонена.{why}\n"
                f"<b>{fmt_gram(s['amount'], 9)} GRAM</b> вернулись на баланс.",
                tab="sell",
            )
            self.notify_admins(
                f"Продажа №{sell_id} отклонена, GRAM возвращены. {self.label(admin_id)}{why}"
            )
