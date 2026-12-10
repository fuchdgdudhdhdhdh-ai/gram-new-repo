"""Сообщения и кнопки в чате с ботом."""
from __future__ import annotations

import logging

from .money import fmt_gram, fmt_rub
from .services import Service, UserError
from .telegram import TelegramError
from .ui import (app_button, btn, esc, kb_cancel_only, kb_review, kb_sell, keyboard)

log = logging.getLogger("bot")

MAX_FILE = 20 * 1024 * 1024        # больше бот не может скачать
INPUT_TTL = 30 * 60

WELCOME = (
    "Привет, {name}! 👋\n\n"
    "Здесь можно обменять <b>GRAM</b> на рубли и обратно.\n\n"
    "<b>Продать</b> — пополните баланс и получите рубли на свой банк.\n"
    "<b>Купить</b> — оставьте заявку, пришлём подходящий ордер.\n"
    "<b>Рефералы</b> — зовите друзей и копите билеты на розыгрыши.\n\n"
    "Всё это — в приложении 👇"
)

ADMIN_HELP = (
    "<b>Команды админа</b>\n"
    "/rate 95,5 — курс покупки на сегодня\n"
    "/sellrate 80 — курс, по которому покупаем GRAM у людей\n"
    "/order 5000 95 — новый ордер: сумма в ₽ и курс\n"
    "/balance ID +10 комментарий — изменить баланс (или -10)\n"
    "/pending — повторно прислать все дела, которые ждут вас\n"
    "/assign НОМЕР_ПЕРЕВОДА ID — зачислить перевод без получателя\n"
    "/cancel — отменить ввод\n\n"
    "Все заявки и неопознанные переводы — в приложении на вкладке «Админ»."
)


class Bot:
    def __init__(self, service: Service, telegram):
        self.s = service
        self.tg = telegram

    @property
    def url(self) -> str:
        return self.s.config.public_url

    def reply(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        self.s.send(chat_id, text, markup)

    async def handle(self, update: dict) -> None:
        if "callback_query" in update:
            await self._callback(update["callback_query"])
        elif "message" in update:
            await self._message(update["message"])

    # ---------- сообщения ----------

    async def _message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        if chat.get("id") == self.s.config.support_forum_chat_id and msg.get("message_thread_id"):
            await self._support_admin_reply(msg)
            return
        if chat.get("type") != "private" or "from" not in msg:
            return
        user = msg["from"]
        user_id = user["id"]
        text = (msg.get("text") or "").strip()
        command, _, args = text.partition(" ")
        command = command.split("@")[0].lower()
        args = args.strip()

        self.s.touch_user(user, args if command == "/start" else "")

        if command == "/start":
            self.s.db.run("DELETE FROM admin_input WHERE admin_id = ?", user_id)
            self.reply(user_id, WELCOME.format(name=esc(user.get("first_name") or "друг")),
                       keyboard(app_button(self.url)))
            if self.s.is_admin(user_id):
                self.reply(user_id, ADMIN_HELP)
            return
        try:
            if self.s.is_admin(user_id):
                pending = self._input(user_id)
                if pending and pending["kind"] == "spaid_file" and ("document" in msg or "photo" in msg):
                    await self._admin_payout_attachment(user_id, pending, msg)
                    return
            if self.s.is_admin(user_id) and await self._admin_message(user_id, text, command, args):
                return
            if "document" in msg:
                await self._document(user_id, msg["document"])
            elif "photo" in msg and self.s.can_send_receipt(user_id):
                self.reply(user_id, "Это фото, а нужен <b>PDF-файл</b>. В приложении банка "
                                    "откройте чек и сохраните его как PDF.")
            else:
                await self._user_text(user_id, text)
        except UserError as e:
            self.reply(user_id, esc(e))

    async def _support_admin_reply(self, msg: dict) -> None:
        admin = msg.get("from") or {}
        if not self.s.is_admin(int(admin.get("id") or 0)):
            return
        thread_id = int(msg["message_thread_id"])
        topic = self.s.db.one("SELECT user_id FROM support_topics WHERE thread_id = ?", thread_id)
        if not topic:
            return
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            return
        user_id = int(topic["user_id"])
        self.s.db.run("INSERT INTO support_messages(user_id, sender, text, created_at) VALUES (?, 'admin', ?, ?)",
                      user_id, text, self.s.now())
        self.reply(user_id, "💬 <b>Поддержка:</b>\n" + esc(text),
                    keyboard([btn("Ответить", "u:support_reply:0")]))

    async def _user_text(self, user_id: int, text: str) -> None:
        if self.s.db.get(f"support_reply:{user_id}") == "1":
            if not text or text.startswith("/"):
                self.reply(user_id, "Отправьте текстовое сообщение для техподдержки.")
                return
            topic = self.s.db.one("SELECT thread_id FROM support_topics WHERE user_id = ?", user_id)
            if not topic or not self.s.config.support_forum_chat_id:
                self.s.db.run("DELETE FROM settings WHERE key = ?", f"support_reply:{user_id}")
                raise UserError("Не удалось найти диалог с техподдержкой. Откройте раздел поддержки в приложении.")
            await self.tg.call("sendMessage", {
                "chat_id": self.s.config.support_forum_chat_id,
                "message_thread_id": int(topic["thread_id"]),
                "text": "👤 <b>Ответ клиента из бота</b>\n\n" + esc(text[:4000]),
                "parse_mode": "HTML",
            })
            self.s.db.run("DELETE FROM settings WHERE key = ?", f"support_reply:{user_id}")
            self.s.db.run(
                "INSERT INTO support_messages(user_id, sender, text, created_at) VALUES (?, 'user', ?, ?)",
                user_id, text[:4000], self.s.now(),
            )
            self.reply(user_id, "Сообщение отправлено техподдержке.",
                       keyboard([btn("Ещё одно сообщение", "u:support_reply:0")]))
            return
        row = self.s.active_buy(user_id)
        if row and text and not text.startswith("/"):
            if row["status"] == "await_address":
                buy_id, address = self.s.draft_address(user_id, text)
                self.reply(
                    user_id,
                    "Проверьте адрес — после отправки GRAM перевод не отменить:\n\n"
                    f"<code>{esc(address)}</code>",
                    keyboard([btn("✅ Всё верно", f"u:addr_ok:{buy_id}")],
                             [btn("Ввести другой", f"u:addr_edit:{buy_id}")]),
                )
                return
            if row["status"] == "await_receipt":
                self.reply(user_id, "Сейчас нужен чек: прикрепите <b>PDF-файл</b> 📎")
                return
        if text and not text.startswith("/"):
            topic = self.s.db.one("SELECT thread_id FROM support_topics WHERE user_id = ?", user_id)
            if topic and self.s.config.support_forum_chat_id:
                message = "👤 <b>Ответ клиента из бота</b>\n\n" + esc(text[:4000])
                await self.tg.call("sendMessage", {
                    "chat_id": self.s.config.support_forum_chat_id,
                    "message_thread_id": int(topic["thread_id"]),
                    "text": message, "parse_mode": "HTML",
                })
                self.s.db.run(
                    "INSERT INTO support_messages(user_id, sender, text, created_at) VALUES (?, 'user', ?, ?)",
                    user_id, text[:4000], self.s.now(),
                )
                self.reply(user_id, "Сообщение отправлено в поддержку. Ответ придёт сюда же.")
                return
        self.reply(user_id, "Все действия — в приложении 👇",
                   keyboard(app_button(self.url)))

    async def _document(self, user_id: int, doc: dict) -> None:
        if not self.s.can_send_receipt(user_id):
            self.reply(user_id, "Сейчас чек не нужен. Статус заявки видно в приложении.",
                       keyboard(app_button(self.url, tab="buy")))
            return
        name = (doc.get("file_name") or "").lower()
        if doc.get("mime_type") != "application/pdf" and not name.endswith(".pdf"):
            raise UserError("Нужен именно PDF-файл. Другие форматы не принимаем")
        if doc.get("file_size", 0) > MAX_FILE:
            raise UserError("Файл больше 20 МБ. Пришлите обычный чек из банка")
        try:
            head = await self.tg.file_head(doc["file_id"])
        except TelegramError:
            raise UserError("Не получилось открыть файл. Отправьте его ещё раз") from None
        if b"%PDF-" not in head:
            raise UserError("Это не настоящий PDF. Сохраните чек из банка заново")
        self.s.submit_receipt(user_id, doc["file_id"], doc.get("file_unique_id", ""))

    async def _admin_payout_attachment(self, admin_id: int, pending, msg: dict) -> None:
        sell_id = int(pending["ref_id"])
        kind = pending["draft"]
        if kind == "pdf":
            doc = msg.get("document") or {}
            name = (doc.get("file_name") or "").lower()
            if doc.get("mime_type") != "application/pdf" and not name.endswith(".pdf"):
                raise UserError("Пришлите именно PDF-файл или отмените действие командой /cancel")
            if doc.get("file_size", 0) > MAX_FILE:
                raise UserError("PDF больше 20 МБ. Пришлите файл меньшего размера")
            try:
                head = await self.tg.file_head(doc["file_id"])
            except (TelegramError, KeyError):
                raise UserError("Не получилось проверить PDF. Отправьте его ещё раз") from None
            if b"%PDF-" not in head:
                raise UserError("Файл не похож на PDF. Отправьте настоящий PDF-чек")
            file_id = doc["file_id"]
        elif kind == "photo":
            photos = msg.get("photo") or []
            if not photos:
                raise UserError("Пришлите скриншот как фото или отмените действие командой /cancel")
            photo = max(photos, key=lambda p: (p.get("width", 0) * p.get("height", 0)))
            if photo.get("file_size", 0) > MAX_FILE:
                raise UserError("Скриншот слишком большой. Пришлите изображение меньшего размера")
            file_id = photo["file_id"]
        else:
            raise UserError("Шаг отправки файла устарел. Начните подтверждение заново")
        self.s.sell_paid(admin_id, sell_id, kind, file_id)
        self._clear_input(admin_id)
        self.reply(admin_id, f"Выплата по заявке №{sell_id} подтверждена, вложение отправлено клиенту.")

    # ---------- сообщения админа ----------

    def _set_input(self, admin_id: int, kind: str, ref_id: int | None = None,
                   draft: str = "") -> None:
        self.s.db.run(
            "INSERT OR REPLACE INTO admin_input(admin_id, kind, ref_id, draft, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            admin_id, kind, ref_id, draft, self.s.now(),
        )

    def _input(self, admin_id: int):
        return self.s.db.one(
            "SELECT * FROM admin_input WHERE admin_id = ? AND created_at > ?",
            admin_id, self.s.now() - INPUT_TTL,
        )

    def _clear_input(self, admin_id: int) -> None:
        self.s.db.run("DELETE FROM admin_input WHERE admin_id = ?", admin_id)

    async def _admin_message(self, admin_id: int, text: str, command: str, args: str) -> bool:
        if command == "/cancel":
            self._clear_input(admin_id)
            self.reply(admin_id, "Хорошо, отменил ввод.")
        elif command == "/admin":
            self._summary(admin_id)
        elif command == "/pending":
            if not self.s.resend_pending(admin_id):
                self.reply(admin_id, "Всё разобрано: дел, которые ждут вас, нет.")
        elif command == "/assign":
            parts = args.split()
            if len(parts) != 2 or not all(p.isascii() and p.isdigit() for p in parts):
                raise UserError("Напишите так: /assign НОМЕР_ПЕРЕВОДА ID_ПОЛЬЗОВАТЕЛЯ")
            self.s.assign_deposit(admin_id, int(parts[0]), int(parts[1]))
        elif command == "/rate":
            if args:
                self.s.set_buy_rate(admin_id, args)
                self._clear_input(admin_id)
            else:
                self._ask_rate(admin_id)
        elif command == "/sellrate":
            if not args:
                raise UserError("Напишите так: /sellrate 80")
            self.s.set_sell_rate(admin_id, args)
        elif command == "/order":
            if args:
                self._new_order(admin_id, args)
            else:
                self._ask_order(admin_id)
        elif command == "/balance":
            parts = args.split(maxsplit=2)
            if len(parts) < 2 or not (parts[0].isascii() and parts[0].isdigit()):
                raise UserError("Напишите так: /balance 123456789 +10 комментарий")
            self.s.adjust_balance(admin_id, int(parts[0]), parts[1],
                                  parts[2] if len(parts) > 2 else "")
        else:
            pending = self._input(admin_id)
            if not pending or not text or command.startswith("/"):
                return False
            if pending["kind"] == "spaid_file":
                expected = "PDF-документ" if pending["draft"] == "pdf" else "скриншот как фото"
                raise UserError(f"Ожидаю {expected}. Для отмены отправьте /cancel")
            self._answer_input(admin_id, pending, text)
        return True

    def _answer_input(self, admin_id: int, pending, text: str) -> None:
        kind, ref = pending["kind"], pending["ref_id"]
        if kind == "req_parts":
            if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 5:
                raise UserError("Введите число от 1 до 5")
            row = self.s._need(ref, "await_requisites")
            parts = int(text)
            if parts > int(row["payment_limit"] or 1):
                raise UserError(f"Клиент согласен максимум на {row['payment_limit']} платежей")
            self.s.db.run("UPDATE buys SET payment_parts = ?, payment_part = 1 WHERE id = ?", parts, ref)
            self._set_input(admin_id, "req", ref)
            self.reply(admin_id, f"Выбрано платежей: {parts}. Теперь пришлите реквизиты по заявке №{ref} одним сообщением.")
            return
        if kind in ("req", "req_ok"):
            self._set_input(admin_id, "req_ok", ref, text)
            self.reply(
                admin_id,
                f"Отправить эти реквизиты по заявке №{ref}?\n\n<code>{esc(text[:600])}</code>",
                keyboard([btn("✅ Отправить", f"a:reqsend:{ref}")],
                         [btn("Исправить", f"a:req:{ref}")]),
            )
            return
        reason = "" if text == "-" else text
        if kind == "rate":
            self.s.set_buy_rate(admin_id, text)
        elif kind == "neworder":
            self._new_order(admin_id, text)
        elif kind == "bcancel":
            self.s.reject_buy(admin_id, ref, reason)
        elif kind == "srej":
            self.s.sell_reject(admin_id, ref, reason)
        self._clear_input(admin_id)

    def _new_order(self, admin_id: int, text: str) -> None:
        parts = text.split()
        if len(parts) != 2:
            raise UserError("Нужно два числа через пробел: сумма в ₽ и курс. Например: 5000 95,5")
        self.s.add_order(admin_id, parts[0], parts[1])
        self._clear_input(admin_id)

    def _ask_rate(self, admin_id: int) -> None:
        self._set_input(admin_id, "rate")
        self.reply(admin_id, "Пришлите курс покупки числом — сколько ₽ за 1 GRAM.")

    def _ask_order(self, admin_id: int) -> None:
        self._set_input(admin_id, "neworder")
        self.reply(admin_id, "Пришлите сумму в ₽ и курс через пробел.\nНапример: <code>5000 95,5</code>")

    def _summary(self, admin_id: int) -> None:
        db = self.s.db

        def count(sql: str) -> int:
            return db.one(sql)[0]

        rate = self.s.buy_rate()
        held = count("SELECT COALESCE(SUM(balance), 0) FROM users")
        self.reply(
            admin_id,
            "<b>Сейчас</b>\n"
            f"Курс покупки: {fmt_rub(rate['rate']) + ' ₽' if rate else 'не задан'}\n"
            f"Курс продажи: {fmt_rub(self.s.sell_rate())} ₽\n"
            f"Выплат в очереди: {count('SELECT COUNT(*) FROM sells WHERE status = \'pending\'')}\n"
            "Покупок в работе: "
            f"{count('SELECT COUNT(*) FROM buys WHERE status NOT IN (\'done\', \'cancelled\', \'rejected\')')}\n"
            f"Свободных ордеров: {count('SELECT COUNT(*) FROM orders WHERE status = \'open\'')}\n"
            f"GRAM на балансах пользователей: {fmt_gram(held)}\n"
            f"Пользователей: {count('SELECT COUNT(*) FROM users')}",
            keyboard(app_button(self.url, "Открыть админку", "admin")),
        )
        self.reply(admin_id, ADMIN_HELP)

    # ---------- кнопки ----------

    async def _answer(self, query_id: str, text: str = "", alert: bool = False) -> None:
        try:
            await self.tg.call("answerCallbackQuery", {
                "callback_query_id": query_id, "text": text[:190], "show_alert": alert})
        except TelegramError as e:
            log.info("answerCallbackQuery: %s", e)

    async def _keyboard(self, query: dict, markup: dict | None) -> None:
        msg = query.get("message") or {}
        if "message_id" not in msg:
            return
        try:
            await self.tg.call("editMessageReplyMarkup", {
                "chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                "reply_markup": markup or {"inline_keyboard": []},
            })
        except TelegramError as e:
            log.info("editMessageReplyMarkup: %s", e)

    async def _callback(self, query: dict) -> None:
        user_id = query["from"]["id"]
        parts = (query.get("data") or "").split(":")
        self.s.touch_user(query["from"])
        try:
            if parts[0] == "u" and len(parts) == 3:
                note = await self._user_button(query, user_id, parts[1], int(parts[2]))
            elif parts[0] == "a" and self.s.is_admin(user_id):
                note = await self._admin_button(query, user_id, parts[1:])
            else:
                note = "Недоступно"
        except UserError as e:
            await self._answer(query["id"], str(e), alert=True)
            return
        except (ValueError, IndexError):
            note = "Кнопка устарела"
        await self._answer(query["id"], note or "")

    async def _user_button(self, query, user_id: int, action: str, buy_id: int) -> str:
        if action == "support_reply":
            self.s.db.put(f"support_reply:{user_id}", "1")
            self.reply(user_id, "Напишите сообщение для техподдержки.")
            return "Жду сообщение"
        row = self.s.active_buy(user_id)
        if not row or row["id"] != buy_id or row["status"] != "await_address":
            await self._keyboard(query, None)
            raise UserError("Этот шаг уже пройден")
        if action == "addr_ok":
            if not row["address_draft"]:
                raise UserError("Пришлите адрес ещё раз")
            if row["address_draft"] not in ((query.get("message") or {}).get("text") or ""):
                raise UserError("Это старая карточка. Подтвердите последнюю или пришлите адрес заново")
            self.s.set_address(user_id, buy_id, row["address_draft"])
        elif action == "addr_edit":
            self.s.db.run("UPDATE buys SET address_draft = '' WHERE id = ?", buy_id)
            self.reply(user_id, "Пришлите другой адрес сообщением.")
        await self._keyboard(query, None)
        return ""

    async def _admin_button(self, query, admin_id: int, parts: list[str]) -> str:
        action = parts[0]
        if action == "rate":
            self._ask_rate(admin_id)
            return ""
        if action == "neworder":
            self._ask_order(admin_id)
            return ""
        if action == "abort":
            self._clear_input(admin_id)
            await self._keyboard(query, None)
            return "Отменено"
        if action == "back":
            kind, ref = parts[1], int(parts[2])
            await self._keyboard(query, kb_sell(ref) if kind == "spaid" else kb_review(ref))
            return ""

        ref = int(parts[1])
        if action == "req":
            row = self.s._need(ref, "await_requisites")
            self._set_input(admin_id, "req_parts", ref)
            self.reply(
                admin_id,
                f"Клиент согласен максимум на {row['payment_limit']} платежей.\n"
                "Сколько платежей фактически будет? Отправьте число от 1 до "
                f"{row['payment_limit']}. Затем бот запросит реквизиты.",
                keyboard([btn("Не сейчас", "a:abort")]),
            )
        elif action == "reqsend":
            pending = self._input(admin_id)
            if not pending or pending["kind"] != "req_ok" or pending["ref_id"] != ref:
                raise UserError("Черновик устарел. Нажмите «Ввести реквизиты» ещё раз")
            self.s.set_requisites(admin_id, ref, pending["draft"])
            self._clear_input(admin_id)
            await self._keyboard(query, None)
            return "Отправлено"
        elif action == "bcancel":
            row = self.s.buy(ref)
            if not row or row["status"] in ("done", "cancelled", "rejected"):
                raise UserError("Заявка уже закрыта")
            self._set_input(admin_id, "bcancel", ref)
            self.reply(admin_id, f"Отмена заявки №{ref}. Напишите причину для клиента или «-» без причины.",
                       keyboard([btn("Не отменять", "a:abort")]))
        elif action == "srej":
            self._set_input(admin_id, "srej", ref)
            self.reply(admin_id, f"Отклоняем продажу №{ref}. Напишите причину или «-» без причины.",
                       keyboard([btn("Не отклонять", "a:abort")]))
        elif action == "badrcpt":
            self.s.request_receipt_again(admin_id, ref)
            await self._keyboard(query, kb_cancel_only(ref))
            return "Попросили новый чек"
        elif action == "done":
            self.s._need(ref, "review")
            await self._keyboard(query, keyboard(
                [btn("Да, GRAM уже отправлен", f"a:done2:{ref}")],
                [btn("Назад", f"a:back:done:{ref}")]))
            return "Подтвердите"
        elif action == "done2":
            self.s.complete_buy(admin_id, ref)
            await self._keyboard(query, None)
            return "Готово"
        elif action == "spaid":
            await self._keyboard(query, keyboard(
                [btn("Да, перевод сделан", f"a:spaid2:{ref}")],
                [btn("Назад", f"a:back:spaid:{ref}")]))
            return "Подтвердите"
        elif action == "spaid2":
            await self._keyboard(query, keyboard(
                [btn("Без вложения", f"a:spaidnone:{ref}")],
                [btn("Прикрепить PDF", f"a:spaidpdf:{ref}")],
                [btn("Прикрепить скриншот", f"a:spaidphoto:{ref}")],
                [btn("Назад", f"a:back:spaid:{ref}")]))
            return "Выберите вложение"
        elif action == "spaidnone":
            self.s.sell_paid(admin_id, ref)
            await self._keyboard(query, None)
            return "Выплата подтверждена"
        elif action in ("spaidpdf", "spaidphoto"):
            row = self.s.db.one("SELECT status FROM sells WHERE id = ?", ref)
            if not row or row["status"] != "pending":
                raise UserError("Заявка уже закрыта")
            kind = "pdf" if action == "spaidpdf" else "photo"
            self._set_input(admin_id, "spaid_file", ref, kind)
            await self._keyboard(query, None)
            self.reply(
                admin_id,
                f"Пришлите {'PDF-файл' if kind == 'pdf' else 'скриншот именно как фото'} для заявки №{ref}. "
                "Файл будет переслан клиенту вместе с подтверждением выплаты. "
                "Для отмены отправьте /cancel.",
            )
            return "Ожидаю вложение"
        return ""
