"""Покупка GRAM.

waiting → offered → await_requisites → await_payment → await_receipt
        → await_address → review → done
Из любого незавершённого шага заявка может уйти в cancelled / rejected.
"""
from __future__ import annotations

from ..money import fmt_gram, fmt_rub, gram_for_rub, parse_rub
from ..ton import normalize_address
from ..ui import btn, esc, first_line, kb_cancel_only, kb_requisites, kb_review, keyboard
from .base import Base, UserError

ACTIVE = ("waiting", "offered", "await_requisites", "await_payment",
          "await_receipt", "await_address", "review")
# пока пользователь не сообщил об оплате
BEFORE_PAYMENT = ("waiting", "offered", "await_requisites", "await_payment")
# пока реквизиты не выданы: деньги точно не уходили, ордер можно отдать другому
BEFORE_REQUISITES = ("waiting", "offered", "await_requisites")


class BuyMixin(Base):
    def buy(self, buy_id: int):
        return self.db.one("SELECT * FROM buys WHERE id = ?", buy_id)

    def active_buy(self, user_id: int):
        marks = ",".join("?" * len(ACTIVE))
        return self.db.one(
            f"SELECT * FROM buys WHERE user_id = ? AND status IN ({marks})", user_id, *ACTIVE
        )

    def order(self, order_id: int):
        return self.db.one("SELECT * FROM orders WHERE id = ?", order_id)

    def _move(self, buy_id: int, status: str, deadline: int | None = None, **fields) -> None:
        columns = {"status": status, "deadline": deadline, "reminders": 0,
                   "changed_at": self.now(), **fields}
        sets = ", ".join(f"{name} = ?" for name in columns)
        self.db.run(f"UPDATE buys SET {sets} WHERE id = ?", *columns.values(), buy_id)

    def _need(self, buy_id: int, *statuses: str, user_id: int | None = None):
        row = self.buy(buy_id)
        if not row or (user_id is not None and row["user_id"] != user_id):
            raise UserError("Заявка не найдена")
        if row["status"] not in statuses:
            raise UserError("Заявка уже перешла на другой шаг. Обновите экран")
        return row

    def _deal(self, buy) -> tuple[int, int, int]:
        """(сумма в копейках, курс, GRAM) по ордеру этой заявки."""
        order = self.order(buy["order_id"])
        return order["amount"], order["rate"], gram_for_rub(order["amount"], order["rate"])

    def _payment_amount(self, buy) -> int:
        total, _, _ = self._deal(buy)
        parts = max(1, int(buy['payment_parts'] or 1))
        part = max(1, int(buy['payment_part'] or 1))
        base, remainder = divmod(total, parts)
        return base + (remainder if part == parts else 0)

    def _deal_line(self, buy) -> str:
        amount, rate, gram = self._deal(buy)
        return f"<b>{fmt_gram(gram)} GRAM</b> по {fmt_rub(rate)} ₽ = <b>{fmt_rub(amount)} ₽</b>"

    # ---------- заявка пользователя ----------

    def create_buy(self, user_id: int, *, amount, rate, payment_parts=1) -> int:
        with self.db.tx():
            if self.operators_sleep():
                raise UserError("Все операторы бота спят. В данный момент купить GRAM не получится.")
            current = self.buy_rate()
            if not current:
                raise UserError("Курс ещё не установлен. Загляните чуть позже")
            if str(rate) != str(current["rate"]):
                raise UserError("Курс обновился. Проверьте расчёт и подтвердите ещё раз")
            try:
                want = parse_rub(amount)
            except ValueError as e:
                raise UserError(str(e)) from None
            try:
                payment_parts = int(payment_parts)
            except (TypeError, ValueError):
                raise UserError('Выберите от 1 до 5 платежей') from None
            if payment_parts not in (1, 2, 3, 4, 5):
                raise UserError('Выберите от 1 до 5 платежей')
            if want < self.min_buy():
                raise UserError(f"Минимальная сумма — {fmt_rub(self.min_buy())} ₽")
            if want > self.config.max_buy:
                raise UserError(f"Максимальная сумма — {fmt_rub(self.config.max_buy)} ₽")
            if self.active_buy(user_id):
                raise UserError("У вас уже есть активная заявка")
            now = self.now()
            buy_id = self.db.run(
                "INSERT INTO buys(user_id, want, status, payment_parts, payment_limit, payment_part, created_at, changed_at) "
                "VALUES (?, ?, 'waiting', 1, ?, 1, ?, ?)",
                user_id, want, payment_parts, now, now,
            ).lastrowid
            self.notify_admins(
                f"🛒 <b>Заявка на покупку №{buy_id}</b>: хочет купить на <b>{fmt_rub(want)} ₽</b>\n"
                f"Курс дня: {fmt_rub(current['rate'])} ₽\n"
                f"Максимум платежей: до {payment_parts}\n"
                f"Клиент: {self.label(user_id)}",
                keyboard([btn("➕ Добавить ордер", "a:neworder")]),
            )
            self.notify_user(
                user_id,
                f"Заявка №{buy_id} на <b>{fmt_rub(want)} ₽</b> принята.\n"
                "Ожидайте доступных ордеров — напишем, как только появится подходящий.",
                tab="buy",
            )
            self.match()
        return buy_id

    def cancel_buy(self, user_id: int, buy_id: int) -> None:
        with self.db.tx():
            row = self._need(buy_id, *BEFORE_PAYMENT, user_id=user_id)
            late = row["status"] not in BEFORE_REQUISITES
            self._release_order(row, give_back=not late)
            self._move(buy_id, "cancelled", reason="отменил пользователь")
            warn = ("\n⚠️ Реквизиты уже были выданы: проверьте, не было ли перевода. "
                    "Ордер закрыт и другим не предлагается.") if late else ""
            self.notify_admins(f"Клиент отменил заявку №{buy_id}. {self.label(user_id)}{warn}")
            self.notify_user(user_id, f"Заявка №{buy_id} отменена.", tab="buy")
            self.match()

    def _release_order(self, buy, *, give_back: bool) -> None:
        """give_back — вернуть ордер в очередь для других, иначе закрыть."""
        if not buy["order_id"]:
            return
        if give_back:
            self.db.run(
                "INSERT OR IGNORE INTO declined(user_id, order_id) VALUES (?, ?)",
                buy["user_id"], buy["order_id"],
            )
        self.db.run(
            "UPDATE orders SET status = ? WHERE id = ? AND status IN ('offered', 'taken')",
            "open" if give_back else "cancelled", buy["order_id"],
        )

    # ---------- ордера ----------

    def add_order(self, admin_id: int, amount, rate) -> int:
        try:
            amount_kop = parse_rub(amount)
        except ValueError as e:
            raise UserError(f"Сумма: {e}") from None
        rate_kop = self._rate(rate)
        if amount_kop < 100 or amount_kop > 100_000_000_00:
            raise UserError("Проверьте сумму ордера")
        if gram_for_rub(amount_kop, rate_kop) <= 0:
            raise UserError("На такую сумму не выходит даже 0,0001 GRAM")
        with self.db.tx():
            order_id = self.db.run(
                "INSERT INTO orders(amount, rate, created_by, created_at) VALUES (?, ?, ?, ?)",
                amount_kop, rate_kop, admin_id, self.now(),
            ).lastrowid
            self.match()
            status = self.order(order_id)["status"]
            tail = ("Уже предложен клиенту." if status == "offered" else
                    "Пока нет подходящей заявки (нужна сумма клиента не меньше суммы ордера). "
                    "Ордер ждёт в очереди, назначить вручную можно в приложении.")
            self.notify_admins(
                f"Ордер №{order_id}: {fmt_rub(amount_kop)} ₽ по {fmt_rub(rate_kop)} ₽. {tail}"
            )
        return order_id

    def cancel_order(self, admin_id: int, order_id: int) -> None:
        """Отменяет ордер в любом активном состоянии и безопасно закрывает связанную заявку."""
        with self.db.tx():
            order = self.order(order_id)
            if not order or order["status"] not in ("open", "offered", "taken"):
                raise UserError("Ордер уже отменён или завершён")
            linked = self.db.one(
                "SELECT * FROM buys WHERE order_id = ? AND status IN (" +
                ",".join("?" * len(ACTIVE)) + ") ORDER BY id DESC LIMIT 1",
                order_id, *ACTIVE,
            )
            self.db.run("UPDATE orders SET status = 'cancelled' WHERE id = ?", order_id)
            if linked:
                # Если реквизиты уже отправлены, пользователь мог успеть перевести деньги:
                # заявка закрывается, но оператор получает отдельное предупреждение.
                paid_stage = linked["status"] not in BEFORE_REQUISITES
                self._move(linked["id"], "rejected",
                           reason="Ордер отменён администратором")
                warning = (
                    "\n⚠️ Реквизиты уже были выданы. Если клиент успел перевести деньги, "
                    "нужно отдельно проверить платёж."
                    if paid_stage else ""
                )
                self.notify_user(
                    linked["user_id"],
                    f"Ордер по заявке №{linked['id']} отменён администратором. "
                    "Создайте новую заявку, если хотите продолжить.",
                    tab="buy",
                )
                self.notify_admins(
                    f"Ордер №{order_id} отменён администратором. "
                    f"Связанная заявка №{linked['id']} закрыта.{warning}"
                )
            else:
                self.notify_admins(f"Ордер №{order_id} отменён администратором.")
            self.match()

    def match(self) -> None:
        """Раздаёт свободные ордера: по очереди, тем, чья сумма не меньше ордера."""
        if self.operators_sleep():
            return
        with self.db.tx():
            for order in self.db.all("SELECT * FROM orders WHERE status = 'open' ORDER BY id"):
                row = self.db.one(
                    "SELECT * FROM buys b WHERE status = 'waiting' AND want >= ? AND NOT EXISTS "
                    "(SELECT 1 FROM declined d WHERE d.user_id = b.user_id AND d.order_id = ?) "
                    "ORDER BY id LIMIT 1",
                    order["amount"], order["id"],
                )
                if row:
                    self._offer(order, row)

    def offer_manually(self, admin_id: int, order_id: int, buy_id: int) -> None:
        if self.operators_sleep():
            raise UserError("Операторы спят. Предложить ордер можно будет после открытия бота.")
        with self.db.tx():
            order = self.order(order_id)
            if not order or order["status"] != "open":
                raise UserError("Ордер уже занят или удалён")
            row = self._need(buy_id, "waiting")
            self.db.run(
                "DELETE FROM declined WHERE user_id = ? AND order_id = ?", row["user_id"], order_id
            )
            self._offer(order, row)

    def _offer(self, order, buy) -> None:
        self.db.run("UPDATE orders SET status = 'offered' WHERE id = ?", order["id"])
        self._move(buy["id"], "offered", self.now() + self.config.offer_ttl, order_id=order["id"])
        row = self.buy(buy["id"])
        minutes = self.config.offer_ttl // 60
        self.notify_user(
            row["user_id"],
            "🔔 <b>Появился ордер для вас</b>\n\n"
            f"{self._deal_line(row)}\n\n"
            f"Откройте приложение, чтобы принять или отклонить. Ордер держим {minutes} мин.\n"
            "После оплаты обязательно нужен PDF-чек.",
            "Открыть приложение", "buy",
        )
        self.notify_admins(
            f"Ордер №{order['id']} предложен по заявке №{row['id']}: {self.label(row['user_id'])}",
            kb_cancel_only(row["id"]),
        )

    def accept_offer(self, user_id: int, buy_id: int, order_id: int) -> None:
        if self.operators_sleep():
            raise UserError("Все операторы бота спят. В данный момент купить GRAM не получится.")
        with self.db.tx():
            row = self._need(buy_id, "offered", user_id=user_id)
            if row["order_id"] != order_id:
                raise UserError("Этот ордер уже недоступен. Обновите экран")
            if row["deadline"] and row["deadline"] <= self.now():
                raise UserError("Время ордера вышло")
            self.db.run("UPDATE orders SET status = 'taken' WHERE id = ?", order_id)
            self._move(buy_id, "await_requisites", self.now() + self.config.requisites_ttl)
            self.notify_admins(
                f"🔥 <b>Ордер принят — нужны реквизиты</b> (заявка №{buy_id})\n"
                f"{self._deal_line(row)}\n"
                f"Клиент ждёт: {self.label(user_id)}",
                kb_requisites(buy_id),
            )
            self.notify_user(
                user_id,
                "Ордер ваш. Готовим реквизиты — обычно это 1–2 минуты.",
                tab="buy",
            )

    def decline_offer(self, user_id: int, buy_id: int, order_id: int,
                      remove_buy: bool = False) -> None:
        with self.db.tx():
            row = self._need(buy_id, "offered", user_id=user_id)
            if row["order_id"] != order_id:
                raise UserError("Этот ордер уже недоступен. Обновите экран")
            self._release_order(row, give_back=True)
            if remove_buy:
                self._move(buy_id, "cancelled", order_id=None,
                           reason="пользователь удалил заявку после отклонения ордера")
                self.notify_user(user_id, f"Ордер №{order_id} отклонён, заявка №{buy_id} удалена.", tab="buy")
                self.notify_admins(
                    f"Клиент отклонил ордер №{order_id} и удалил заявку №{buy_id}. {self.label(user_id)}"
                )
            else:
                self._move(buy_id, "waiting", order_id=None)
                self.notify_admins(
                    f"Клиент отклонил ордер №{order_id} (заявка №{buy_id}). {self.label(user_id)}"
                )
            self.match()

    # ---------- оплата ----------

    def set_requisites(self, admin_id: int, buy_id: int, text: str) -> None:
        text = str(text or "").strip()
        if len(text) < 5:
            raise UserError("Слишком короткие реквизиты")
        if len(text) > 600:
            raise UserError("Реквизиты длиннее 600 символов")
        with self.db.tx():
            self._need(buy_id, "await_requisites")
            self._move(buy_id, "await_payment", self.now() + self.config.pay_ttl, requisites=text)
            row = self.buy(buy_id)
            amount = self._payment_amount(row)
            part_note = (f"Платёж {row['payment_part']} из {row['payment_parts']}.\n" if row['payment_parts'] > 1 else "")
            self.notify_user(
                row["user_id"],
                f"💳 <b>{part_note}Переведите ровно {fmt_rub(amount)} ₽</b>\n\n"
                f"<code>{esc(text)}</code>\n\n"
                f"На оплату {self.config.pay_ttl // 60} мин. После перевода нажмите "
                "«Я оплатил» в приложении и пришлите сюда PDF-чек.",
                keyboard([{"text": "📋 Скопировать номер", "copy_text": {"text": first_line(text)}}]),
            )
            self.notify_admins(
                f"Реквизиты по заявке №{buy_id} отправлены клиенту:\n<code>{esc(text)}</code>",
                kb_cancel_only(buy_id),
            )

    def mark_paid(self, user_id: int, buy_id: int) -> None:
        with self.db.tx():
            row = self._need(buy_id, "await_payment", user_id=user_id)
            self._move(buy_id, "await_receipt")
            amount = self._payment_amount(row)
            self.notify_user(
                user_id,
                "📎 Теперь пришлите сюда, в этот чат, <b>чек в PDF</b>.\n"
                "Скриншоты и фото не подойдут: в приложении банка выберите "
                "«Квитанция» или «Чек» и сохраните файлом.",
                tab="buy",
            )
            self.notify_admins(
                f"Клиент нажал «Я оплатил» по заявке №{buy_id} "
                f"({fmt_rub(amount)} ₽, платёж {row['payment_part']} из {row['payment_parts']}). Ждём PDF-чек.",
                kb_cancel_only(buy_id),
            )

    def can_send_receipt(self, user_id: int) -> bool:
        row = self.active_buy(user_id)
        return bool(row) and row["status"] in (
            "await_payment", "await_receipt", "await_address", "review")

    def submit_receipt(self, user_id: int, file_id: str, unique_id: str = "") -> str:
        """Возвращает новый статус заявки."""
        current = self.active_buy(user_id)
        if current and unique_id:
            reused = self.db.one(
                "SELECT id FROM buys WHERE receipt_uid = ? AND id != ?", unique_id, current["id"])
            if reused:
                self.notify_admins(
                    f"⚠️ Клиент прислал по заявке №{current['id']} чек, который уже был в заявке "
                    f"№{reused['id']}. {self.label(user_id)}")
                raise UserError("Этот чек уже использован в другой заявке. Пришлите чек именно по этому переводу")
        with self.db.tx():
            row = self.active_buy(user_id)
            if not row or not self.can_send_receipt(user_id):
                raise UserError("Сейчас чек не нужен")
            buy_id = row["id"]
            if row["status"] in ("await_payment", "await_receipt"):
                if row['payment_part'] < row['payment_parts']:
                    next_part = row['payment_part'] + 1
                    status = 'await_payment'
                    self._move(buy_id, status, self.now() + self.config.pay_ttl,
                               payment_part=next_part, receipt_file=file_id, receipt_uid=unique_id)
                else:
                    status = "review" if row["address"] else "await_address"
                    self._move(buy_id, status, receipt_file=file_id, receipt_uid=unique_id)
            else:   # прислали ещё один файл
                status = row["status"]
                self.db.run("UPDATE buys SET receipt_file = ?, receipt_uid = ? WHERE id = ?",
                            file_id, unique_id, buy_id)
            row = self.buy(buy_id)
            caption = (f"🧾 <b>Чек по заявке №{buy_id}</b>\n{self._deal_line(row)}\n"
                       f"Клиент: {self.label(user_id)}")
            if status == 'await_payment':
                caption += '\n\nЧек принят, ожидается следующий платёж.'
            if status == "await_address":
                caption += "\n\nАдрес для GRAM клиент пришлёт следующим шагом."
            for admin_id in self.config.admin_ids:
                self.send(admin_id, caption, kb_cancel_only(buy_id) if status != "review" else None,
                          method="sendDocument", document=file_id)
            if status == 'await_payment':
                self.notify_user(
                    user_id,
                    f"Чек за платёж {row['payment_part'] - 1} получили ✅\n"
                    f"Теперь оплатите следующий платёж: <b>{fmt_rub(self._payment_amount(row))} ₽</b>. Реквизиты те же.",
                    tab='buy',
                )
            elif status == "await_address":
                self.notify_user(
                    user_id,
                    "Чек получили ✅\nТеперь пришлите <b>адрес кошелька</b>, куда отправить GRAM — "
                    "сообщением сюда или в приложении.",
                    "Ввести адрес", "buy",
                )
            elif status != 'await_payment':
                self.notify_user(user_id, "Чек получили ✅ Проверяем оплату.", tab="buy")
                if row["status"] == "review":
                    self._notify_review(row)
        return status

    def check_address(self, raw) -> str:
        address = str(raw or "").strip()
        try:
            normalize_address(address)
            if normalize_address(address) == normalize_address(self.deposit_address()):
                raise UserError("Это наш адрес для пополнений. Нужен адрес вашего кошелька")
        except ValueError as e:
            raise UserError(str(e)) from None
        return address

    def draft_address(self, user_id: int, raw) -> tuple[int, str]:
        address = self.check_address(raw)
        with self.db.tx():
            row = self.active_buy(user_id)
            if not row or row["status"] != "await_address":
                raise UserError("Сейчас адрес не нужен")
            self.db.run("UPDATE buys SET address_draft = ? WHERE id = ?", address, row["id"])
        return row["id"], address

    def set_address(self, user_id: int, buy_id: int, raw) -> None:
        address = self.check_address(raw)
        with self.db.tx():
            self._need(buy_id, "await_address", user_id=user_id)
            self._move(buy_id, "review", address=address, address_draft="")
            row = self.buy(buy_id)
            self._notify_review(row)
            self.notify_user(
                user_id,
                "Адрес сохранён:\n"
                f"<code>{esc(address)}</code>\n\n"
                "Проверяем оплату и отправляем GRAM. Напишем, когда всё будет готово.",
                tab="buy",
            )

    def _review_card(self, row) -> str:
        _, _, gram = self._deal(row)
        return (
            f"📤 <b>Заявка №{row['id']}: проверьте оплату и отправьте GRAM</b>\n"
            f"{self._deal_line(row)}\n\n"
            f"Сколько: <code>{fmt_gram(gram).replace(chr(160), '')}</code> GRAM\n"
            f"Куда: <code>{esc(row['address'])}</code>\n\n"
            f"Клиент: {self.label(row['user_id'])}"
        )

    def _notify_review(self, row) -> None:
        self.notify_admins(self._review_card(row), kb_review(row["id"]))

    # ---------- решения админа ----------

    def complete_buy(self, admin_id: int, buy_id: int) -> None:
        with self.db.tx():
            row = self._need(buy_id, "review")
            _, _, gram = self._deal(row)
            self.db.run("UPDATE orders SET status = 'done' WHERE id = ?", row["order_id"])
            self._move(buy_id, "done")
            self.notify_user(
                row["user_id"],
                f"🎉 Отправили <b>{fmt_gram(gram)} GRAM</b> по заявке №{buy_id}.\n"
                f"Кошелёк: <code>{esc(row['address'])}</code>\nСпасибо за сделку!",
                tab="buy",
            )
            self.notify_admins(f"✅ Заявка №{buy_id} завершена. {self.label(admin_id)}")

    def request_receipt_again(self, admin_id: int, buy_id: int) -> None:
        with self.db.tx():
            row = self._need(buy_id, "await_address", "review")
            self._move(buy_id, "await_receipt")
            self.notify_user(
                row["user_id"],
                f"По заявке №{buy_id} нужен другой чек.\n"
                "Пришлите сюда PDF-квитанцию именно по этому переводу.",
                tab="buy",
            )
            self.notify_admins(f"Запросили новый чек по заявке №{buy_id}.", kb_cancel_only(buy_id))

    def reject_buy(self, admin_id: int, buy_id: int, reason: str = "") -> None:
        reason = (reason or "").strip()[:300]
        with self.db.tx():
            row = self._need(buy_id, *ACTIVE)
            # если об оплате уже сообщили, ордер не раздаём повторно
            self._release_order(row, give_back=row["status"] in BEFORE_REQUISITES)
            self._move(buy_id, "rejected", reason=reason)
            why = f"\nПричина: {esc(reason)}" if reason else ""
            support = (f"\nЕсли вы уже перевели деньги, напишите @{self.support_username()}."
                       if self.support_username() else
                       "\nЕсли вы уже перевели деньги, свяжитесь с оператором.")
            self.notify_user(
                row["user_id"], f"Заявка №{buy_id} отклонена.{why}{support}", tab="buy"
            )
            self.notify_admins(f"Заявка №{buy_id} отклонена. {self.label(admin_id)}{why}")
            self.match()

    def resend_receipt(self, admin_id: int, buy_id: int) -> None:
        row = self.buy(buy_id)
        if not row or not row["receipt_file"]:
            raise UserError("Чека по этой заявке нет")
        self.send(admin_id, f"Чек по заявке №{buy_id}", method="sendDocument",
                  document=row["receipt_file"])
