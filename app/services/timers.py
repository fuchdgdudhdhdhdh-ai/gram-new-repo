"""Всё, что происходит по времени: сроки, напоминания, утренний курс."""
from __future__ import annotations

from datetime import datetime

from ..money import fmt_rub
from ..ui import btn, kb_requisites, kb_review, kb_cancel_only, kb_sell, keyboard
from .base import MSK
from .buy import BuyMixin
from .sell import SellMixin

RATE_HOUR = 6
USER_NUDGE = 10 * 60
REVIEW_NUDGE = 15 * 60
SELL_NUDGE = 30 * 60
REQ_NUDGE = 2 * 60


class Service(SellMixin, BuyMixin):
    """Вся бизнес-логика приложения."""

    def tick(self) -> None:
        self._expire_offers()
        self._watch_buys()
        self._watch_sells()
        self._rate_reminder()
        self.match()

    def resend_pending(self, admin_id: int) -> int:
        """Повторяет карточки всех дел, которые ждут решения админа.
        Нужна, если сообщение потерялось или его удалили."""
        sent = 0
        for row in self.db.all("SELECT id FROM sells WHERE status = 'pending' ORDER BY id"):
            self.send(admin_id, self._sell_card(row["id"]), kb_sell(row["id"]))
            sent += 1
        for row in self.db.all(
            "SELECT * FROM buys WHERE status IN "
            "('await_requisites','await_payment','await_receipt','await_address','review') ORDER BY id"
        ):
            if row["status"] == "review":
                self.send(admin_id, self._review_card(row), kb_review(row["id"]))
            elif row["status"] == "await_requisites":
                self.send(admin_id, f"🔥 Клиент ждёт реквизиты (заявка №{row['id']})\n"
                                    f"{self._deal_line(row)}\nКлиент: {self.label(row['user_id'])}",
                          kb_requisites(row["id"]))
            else:
                step = {"await_payment": "оплату", "await_receipt": "PDF-чек",
                        "await_address": "адрес кошелька"}[row["status"]]
                self.send(admin_id, f"Заявка №{row['id']}: ждём {step}.\n{self._deal_line(row)}\n"
                                    f"Клиент: {self.label(row['user_id'])}",
                          kb_cancel_only(row["id"]))
            sent += 1
        return sent

    def _expire_offers(self) -> None:
        for row in self.db.all(
            "SELECT * FROM buys WHERE status = 'offered' AND deadline <= ?", self.now()
        ):
            with self.db.tx():
                self._release_order(row, give_back=True)
                self._move(row["id"], "waiting", order_id=None)
                self.notify_user(
                    row["user_id"],
                    "Время на ответ по ордеру вышло. Заявка остаётся в очереди — "
                    "напишем про следующий.",
                    tab="buy",
                )
                self.notify_admins(
                    f"Клиент не ответил на ордер №{row['order_id']} (заявка №{row['id']})."
                )

    def _bump(self, buy_id: int) -> None:
        self.db.run("UPDATE buys SET reminders = reminders + 1 WHERE id = ?", buy_id)

    def _watch_buys(self) -> None:
        now = self.now()
        rows = self.db.all(
            "SELECT * FROM buys WHERE status IN "
            "('await_requisites','await_payment','await_receipt','await_address','review')"
        )
        for row in rows:
            buy_id, status = row["id"], row["status"]
            waited = now - row["changed_at"]
            sent = row["reminders"]
            with self.db.tx():
                if status == "await_requisites":
                    if row["deadline"] <= now:
                        self._release_order(row, give_back=True)
                        self._move(buy_id, "cancelled", reason="не выдали реквизиты")
                        self.notify_user(
                            row["user_id"],
                            f"Не успели выдать реквизиты по заявке №{buy_id}, поэтому отменили её. "
                            "Ничего переводить не нужно. Создайте заявку ещё раз.",
                            tab="buy",
                        )
                        self.notify_admins(f"⌛ Заявка №{buy_id} отменена: реквизиты не введены.")
                    elif sent < 3 and waited >= REQ_NUDGE * (sent + 1):
                        self._bump(buy_id)
                        self.notify_admins(
                            f"⏰ Клиент всё ещё ждёт реквизиты по заявке №{buy_id}:\n"
                            f"{self._deal_line(row)}",
                            kb_requisites(buy_id),
                        )
                elif status == "await_payment" and not sent and row["deadline"] <= now:
                    # не отменяем сами: деньги могли уже уйти
                    self._bump(buy_id)
                    self.notify_user(
                        row["user_id"],
                        f"Время на оплату по заявке №{buy_id} вышло.\n"
                        "Если вы перевели деньги — нажмите «Я оплатил» и пришлите чек. "
                        "Если нет — отмените заявку и не переводите.",
                        tab="buy",
                    )
                    self.notify_admins(
                        f"⌛ Заявка №{buy_id}: срок оплаты вышел, «Я оплатил» не нажато.",
                        kb_cancel_only(buy_id),
                    )
                elif status in ("await_receipt", "await_address") and not sent and waited >= USER_NUDGE:
                    self._bump(buy_id)
                    need = ("PDF-чек" if status == "await_receipt" else "адрес кошелька для GRAM")
                    self.notify_user(
                        row["user_id"],
                        f"Напоминаем: по заявке №{buy_id} ждём {need}.",
                        tab="buy",
                    )
                    self.notify_admins(
                        f"Заявка №{buy_id}: клиент 10 минут не присылает {need}.",
                        kb_cancel_only(buy_id),
                    )
                elif status == "review" and not sent and waited >= REVIEW_NUDGE:
                    self._bump(buy_id)
                    self.notify_admins(
                        f"⏰ Заявка №{buy_id} ждёт проверки уже 15 минут.", kb_review(buy_id)
                    )

    def _watch_sells(self) -> None:
        for row in self.db.all(
            "SELECT id FROM sells WHERE status = 'pending' AND reminded = 0 AND created_at <= ?",
            self.now() - SELL_NUDGE,
        ):
            with self.db.tx():
                self.db.run("UPDATE sells SET reminded = 1 WHERE id = ?", row["id"])
                self.notify_admins(
                    "⏰ Ждёт выплаты уже 30 минут:\n\n" + self._sell_card(row["id"]),
                    kb_sell(row["id"]),
                )

    def _rate_reminder(self) -> None:
        """В 06:00 МСК просим курс; не ввели — действует последний."""
        local = datetime.fromtimestamp(self.now(), MSK)
        day = self.today()
        if local.hour < RATE_HOUR or self.db.get("rate_reminder") == day:
            return
        with self.db.tx():
            self.db.put("rate_reminder", day)
            current = self.buy_rate()
            if current and current["day"] == day:
                return
            if current:
                tail = (f"Если не вводить, останется прошлый: "
                        f"<b>{fmt_rub(current['rate'])} ₽</b>.")
            else:
                tail = "Пока курса нет, покупка в приложении закрыта."
            self.notify_admins(
                f"☀️ Доброе утро. Введите курс покупки на сегодня.\n{tail}",
                keyboard([btn("✏️ Ввести курс", "a:rate")]),
            )
