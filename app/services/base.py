"""Общее для всех разделов: пользователи, курсы, уведомления."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..config import Config
from ..db import Database
from ..money import fmt_rub, parse_rub
from ..ui import app_button, keyboard, user_label

MSK = timezone(timedelta(hours=3), "MSK")
TICKETS_PER_REFERRAL = 10


class UserError(Exception):
    """Ошибка, текст которой можно показать человеку."""


class Base:
    def __init__(self, db: Database, config: Config, clock: Callable[[], float] = time.time):
        self.db = db
        self.config = config
        self.clock = clock
        self.bot_username = ""
        self.on_notify: Callable[[], None] = lambda: None

    # ---------- время ----------

    def now(self) -> int:
        return int(self.clock())

    def today(self) -> str:
        return datetime.fromtimestamp(self.now(), MSK).strftime("%Y-%m-%d")

    # ---------- уведомления ----------

    def send(self, chat_id: int, text: str, markup: dict | None = None,
             method: str = "sendMessage", **extra) -> None:
        payload = {"chat_id": chat_id, "parse_mode": "HTML", **extra}
        if method == "sendMessage":
            payload["text"] = text
            payload["link_preview_options"] = {"is_disabled": True}
        else:
            payload["caption"] = text
        if markup and markup.get("inline_keyboard"):
            payload["reply_markup"] = markup
        self.db.run(
            "INSERT INTO outbox(chat_id, method, payload, created_at) VALUES (?, ?, ?, ?)",
            chat_id, method, json.dumps(payload, ensure_ascii=False), self.now(),
        )
        self.on_notify()

    def notify_user(self, user_id: int, text: str, button: str = "Открыть приложение",
                    tab: str = "") -> None:
        self.send(user_id, text, keyboard(app_button(self.config.public_url, button, tab)))

    def notify_admins(self, text: str, markup: dict | None = None, **extra) -> None:
        for admin_id in self.config.admin_ids:
            self.send(admin_id, text, markup, **extra)
        for row in self.db.all("SELECT id FROM admins"):
            self.send(int(row["id"]), text, markup, **extra)

    def is_owner(self, user_id: int) -> bool:
        return int(user_id) in self.config.admin_ids

    def is_admin(self, user_id: int) -> bool:
        return self.is_owner(user_id) or bool(
            self.db.one("SELECT 1 FROM admins WHERE id = ?", int(user_id))
        )

    def admin_list(self) -> list[dict]:
        owners = [{"id": int(uid), "role": "owner"} for uid in self.config.admin_ids]
        admins = [{"id": int(row["id"]), "role": "admin"}
                  for row in self.db.all("SELECT id FROM admins ORDER BY id")]
        return owners + admins

    def add_admin(self, owner_id: int, raw_id) -> int:
        try:
            admin_id = int(str(raw_id).strip())
        except (TypeError, ValueError):
            raise UserError("Введите числовой Telegram ID") from None
        if admin_id <= 0 or len(str(admin_id)) > 15:
            raise UserError("Telegram ID должен содержать от 1 до 15 цифр")
        if self.is_owner(admin_id):
            raise UserError("Этот пользователь уже является владельцем")
        with self.db.tx():
            self.db.run(
                "INSERT INTO admins(id, created_by, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO NOTHING", admin_id, owner_id, self.now(),
            )
        return admin_id

    def remove_admin(self, owner_id: int, raw_id) -> int:
        try:
            admin_id = int(str(raw_id).strip())
        except (TypeError, ValueError):
            raise UserError("Выберите администратора из списка") from None
        if self.is_owner(admin_id):
            raise UserError("Нельзя удалить владельца")
        self.db.run("DELETE FROM admins WHERE id = ?", admin_id)
        return admin_id

    # ---------- пользователи ----------

    def user(self, user_id: int):
        return self.db.one("SELECT * FROM users WHERE id = ?", user_id)

    def label(self, user_id: int) -> str:
        row = self.user(user_id)
        return user_label(row) if row else f"id <code>{user_id}</code>"

    def touch_user(self, tg_user: dict, start_param: str = "") -> None:
        """Создаёт или обновляет пользователя. Реферал засчитывается
        только при самом первом появлении человека."""
        user_id = int(tg_user["id"])
        username = (tg_user.get("username") or "")[:64]
        first_name = (tg_user.get("first_name") or "")[:128]
        with self.db.tx():
            if self.user(user_id):
                self.db.run(
                    "UPDATE users SET username = ?, first_name = ? WHERE id = ?",
                    username, first_name, user_id,
                )
                return
            referrer = None
            found = re.fullmatch(r"ref_(\d{1,15})", start_param or "", re.ASCII)
            if found:
                candidate = int(found.group(1))
                if candidate != user_id and self.user(candidate):
                    referrer = candidate
            self.db.run(
                "INSERT INTO users(id, username, first_name, referrer_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                user_id, username, first_name, referrer, self.now(),
            )
            if referrer:
                self.db.run(
                    "UPDATE users SET tickets = tickets + ? WHERE id = ?",
                    TICKETS_PER_REFERRAL, referrer,
                )
                total = self.user(referrer)["tickets"]
                self.notify_user(
                    referrer,
                    "🎟 По вашей ссылке пришёл новый человек.\n"
                    f"Начислено <b>{TICKETS_PER_REFERRAL} билетов</b>, всего у вас: <b>{total}</b>.",
                    tab="ref",
                )

    def referral_link(self, user_id: int) -> str:
        if not self.bot_username:
            return ""
        short = self.config.miniapp_short
        if short:   # приложение создано в @BotFather через /newapp
            return f"https://t.me/{self.bot_username}/{short}?startapp=ref_{user_id}"
        return f"https://t.me/{self.bot_username}?start=ref_{user_id}"

    # ---------- адрес для пополнения ----------

    def deposit_address(self) -> str:
        """Адрес из админки важнее переменной окружения."""
        return self.db.get("deposit_address") or self.config.deposit_address

    def min_buy(self) -> int:
        """Минимум из админки; если не задан — значение Render."""
        raw = self.db.get("min_buy")
        return int(raw) if raw else self.config.min_buy

    def support_username(self) -> str:
        """Username поддержки из админки; иначе значение Render."""
        raw = self.db.get("support_username")
        return raw if raw is not None else self.config.support_username

    def operators_sleep(self) -> bool:
        """Глобальный режим паузы операторов, сохраняемый в настройках БД."""
        return self.db.get("operators_sleep", "0") == "1"

    # ---------- курсы ----------

    def sell_rate(self) -> int:
        return int(self.db.get("sell_rate") or self.config.default_sell_rate)

    def buy_rate(self):
        """Последний введённый курс: если сегодня не вводили — это вчерашний."""
        return self.db.one(
            "SELECT day, rate FROM rates WHERE day <= ? ORDER BY day DESC LIMIT 1", self.today()
        )

    def set_buy_rate(self, admin_id: int, raw) -> int:
        rate = self._rate(raw)
        with self.db.tx():
            self.db.run(
                "INSERT INTO rates(day, rate, set_by, set_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET rate = excluded.rate, "
                "set_by = excluded.set_by, set_at = excluded.set_at",
                self.today(), rate, admin_id, self.now(),
            )
            self.notify_admins(
                f"📈 Курс покупки на сегодня: <b>{fmt_rub(rate)} ₽</b> за 1 GRAM.\n"
                f"Установил: {self.label(admin_id)}"
            )
        return rate

    def set_sell_rate(self, admin_id: int, raw) -> int:
        rate = self._rate(raw)
        with self.db.tx():
            self.db.put("sell_rate", rate)
            self.notify_admins(
                f"Курс продажи (мы покупаем у людей): <b>{fmt_rub(rate)} ₽</b> за 1 GRAM.\n"
                f"Установил: {self.label(admin_id)}"
            )
        return rate

    @staticmethod
    def _rate(raw) -> int:
        try:
            rate = parse_rub(raw)
        except ValueError as e:
            raise UserError(str(e)) from None
        if not 100 <= rate <= 100_000_00:
            raise UserError("Курс должен быть от 1 до 100 000 ₽")
        return rate
