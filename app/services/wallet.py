"""Пополнения и ручные изменения балансов."""
from __future__ import annotations

from ..money import fmt_gram, parse_gram
from ..ton import Incoming
from ..ui import esc
from .base import Base, UserError

DUST = 10_000_000  # 0.01 GRAM: мельче — без уведомлений, чтобы не спамили


class WalletMixin(Base):
    def _change_balance(self, user_id: int, amount: int, kind: str, ref_id: int | None,
                        note: str = "") -> int:
        """Единственное место, где меняется баланс. Вызывать внутри транзакции."""
        cur = self.db.run(
            "UPDATE users SET balance = balance + ? WHERE id = ? AND balance + ? >= 0",
            amount, user_id, amount,
        )
        if cur.rowcount != 1:
            raise UserError("Недостаточно GRAM на балансе")
        self.db.run(
            "INSERT INTO ledger(user_id, amount, kind, ref_id, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            user_id, amount, kind, ref_id, note, self.now(),
        )
        return self.user(user_id)["balance"]

    def add_deposit(self, tx: Incoming) -> bool:
        """Учитывает перевод ровно один раз (по хешу транзакции)."""
        comment = tx.comment.strip()
        user_id = None
        if comment.isascii() and comment.isdigit() and len(comment) <= 18 and str(int(comment)) == comment:
            if self.user(int(comment)):
                user_id = int(comment)
        with self.db.tx():
            cur = self.db.run(
                "INSERT OR IGNORE INTO deposits(tx_hash, source, amount, comment, user_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                tx.tx_hash, tx.source, tx.amount, comment, user_id, self.now(),
            )
            if cur.rowcount != 1:
                return False
            deposit_id = cur.lastrowid
            amount = fmt_gram(tx.amount, 9)
            if user_id:
                self.db.run(
                    "UPDATE users SET total_in = total_in + ? WHERE id = ?", tx.amount, user_id
                )
                balance = self._change_balance(user_id, tx.amount, "deposit", deposit_id)
                if tx.amount >= DUST:
                    self.notify_user(
                        user_id,
                        f"💎 Пришло <b>{amount} GRAM</b>.\n"
                        f"Баланс: <b>{fmt_gram(balance)} GRAM</b>. Их уже можно продать.",
                        "Продать GRAM", "sell",
                    )
                    self.notify_admins(
                        f"💎 Пополнение <b>{amount} GRAM</b>\nОт: {self.label(user_id)}"
                    )
            elif tx.amount >= DUST:
                self.notify_admins(
                    f"⚠️ Перевод без понятного комментария: <b>{amount} GRAM</b>\n"
                    f"Комментарий: <code>{esc(comment) or 'пусто'}</code>\n"
                    f"Отправитель: <code>{esc(tx.source)}</code>\n\n"
                    f"Номер перевода {deposit_id}. Зачислить пользователю: "
                    f"<code>/assign {deposit_id} ID</code> или вкладка «Админ» в приложении."
                )
        return True

    def assign_deposit(self, admin_id: int, deposit_id: int, user_id: int) -> None:
        with self.db.tx():
            if not self.user(user_id):
                raise UserError("Такого пользователя нет: он должен хотя бы раз открыть бота")
            dep = self.db.one("SELECT * FROM deposits WHERE id = ?", deposit_id)
            cur = self.db.run(
                "UPDATE deposits SET user_id = ? WHERE id = ? AND user_id IS NULL",
                user_id, deposit_id,
            )
            if not dep or cur.rowcount != 1:
                raise UserError("Этот перевод уже зачислен или не найден")
            self.db.run(
                "UPDATE users SET total_in = total_in + ? WHERE id = ?", dep["amount"], user_id
            )
            balance = self._change_balance(
                user_id, dep["amount"], "deposit", deposit_id, f"зачислил админ {admin_id}"
            )
            amount = fmt_gram(dep["amount"], 9)
            self.notify_user(
                user_id,
                f"💎 Зачислено <b>{amount} GRAM</b>.\nБаланс: <b>{fmt_gram(balance)} GRAM</b>.",
                "Продать GRAM", "sell",
            )
            self.notify_admins(
                f"Перевод {deposit_id} ({amount} GRAM) зачислен: {self.label(user_id)}"
            )

    def adjust_balance(self, admin_id: int, user_id: int, raw, note: str = "") -> int:
        text = str(raw).strip()
        sign = -1 if text.startswith("-") else 1
        try:
            amount = sign * parse_gram(text.lstrip("+-"))
        except ValueError as e:
            raise UserError(str(e)) from None
        note = (note or "").strip()[:200]
        with self.db.tx():
            if not self.user(user_id):
                raise UserError("Пользователь не найден")
            balance = self._change_balance(user_id, amount, "admin", None, f"{admin_id}: {note}")
            shown = ("+" if amount > 0 else "") + fmt_gram(amount, 9)
            reason = f"\nКомментарий: {esc(note)}" if note else ""
            self.notify_user(
                user_id,
                f"Баланс изменён оператором: <b>{shown} GRAM</b>.{reason}\n"
                f"Сейчас на балансе: <b>{fmt_gram(balance)} GRAM</b>.",
                tab="sell",
            )
            self.notify_admins(
                f"Баланс изменён на <b>{shown} GRAM</b>: {self.label(user_id)}{reason}\n"
                f"Изменил: {self.label(admin_id)}"
            )
        return balance
