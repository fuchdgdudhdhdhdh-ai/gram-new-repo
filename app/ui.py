"""Клавиатуры и общие куски сообщений бота."""
from __future__ import annotations

from html import escape


def esc(value) -> str:
    return escape(str(value), quote=False)


def btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def keyboard(*rows) -> dict:
    return {"inline_keyboard": [list(r) for r in rows if r]}


def app_button(public_url: str, text: str = "Открыть приложение", tab: str = "") -> list:
    """Кнопка мини-приложения. Telegram принимает только https-адреса."""
    if not public_url.startswith("https://"):
        return []
    url = f"{public_url}/?tab={tab}" if tab else f"{public_url}/"
    return [{"text": text, "web_app": {"url": url}}]


def user_label(row) -> str:
    name = esc(row["first_name"] or "Без имени")
    parts = [f'<a href="tg://user?id={row["id"]}">{name}</a>']
    if row["username"]:
        parts.append(f'@{esc(row["username"])}')
    parts.append(f'id <code>{row["id"]}</code>')
    return ", ".join(parts)


# Кнопки админа под уведомлениями. Вынесены сюда, чтобы «Назад»
# после подтверждения мог вернуть исходный набор.
def kb_sell(sell_id: int) -> dict:
    return keyboard(
        [btn("✅ Деньги отправил", f"a:spaid:{sell_id}")],
        [btn("Отклонить и вернуть GRAM", f"a:srej:{sell_id}")],
    )


def kb_requisites(buy_id: int) -> dict:
    return keyboard(
        [btn("✍️ Ввести реквизиты", f"a:req:{buy_id}")],
        [btn("Отменить заявку", f"a:bcancel:{buy_id}")],
    )


def kb_review(buy_id: int) -> dict:
    return keyboard(
        [btn("✅ GRAM отправил", f"a:done:{buy_id}")],
        [btn("Попросить чек заново", f"a:badrcpt:{buy_id}")],
        [btn("Отклонить сделку", f"a:bcancel:{buy_id}")],
    )


def kb_cancel_only(buy_id: int) -> dict:
    return keyboard([btn("Отменить заявку", f"a:bcancel:{buy_id}")])


def first_line(value: str) -> str:
    """Реквизит для копирования: только первая непустая строка (телефон)."""
    return next((line.strip() for line in str(value or "").splitlines() if line.strip()), "")
