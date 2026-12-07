"""Небольшой клиент Telegram Bot API и отправка очереди уведомлений."""
from __future__ import annotations

import asyncio
import json
import logging

import requests

log = logging.getLogger("telegram")


class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after: int = 0):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after


class Telegram:
    def __init__(self, token: str):
        self._token = token

    def _post(self, method: str, params: dict, timeout: int):
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            data = requests.post(url, json=params, timeout=timeout).json()
        except (requests.RequestException, ValueError) as e:
            # в тексте ошибки requests есть URL с токеном — в логи его не пускаем
            raise TelegramError(0, type(e).__name__) from None
        if not data.get("ok"):
            raise TelegramError(
                data.get("error_code", 0), data.get("description", ""),
                (data.get("parameters") or {}).get("retry_after", 0),
            )
        return data["result"]

    async def call(self, method: str, params: dict | None = None, timeout: int = 20):
        return await asyncio.to_thread(self._post, method, params or {}, timeout)

    def _head(self, file_path: str) -> bytes:
        url = f"https://api.telegram.org/file/bot{self._token}/{file_path}"
        try:
            with requests.get(url, stream=True, timeout=30) as response:
                response.raise_for_status()
                return next(response.iter_content(1024), b"")
        except requests.RequestException as e:
            raise TelegramError(0, type(e).__name__) from None

    async def file_head(self, file_id: str) -> bytes:
        """Первый килобайт файла — чтобы убедиться, что это действительно PDF."""
        info = await self.call("getFile", {"file_id": file_id})
        return await asyncio.to_thread(self._head, info["file_path"])


async def flush_outbox(service, telegram, pause: float = 0.05) -> None:
    """Отправляет накопившиеся уведомления, сохраняя порядок внутри каждого чата."""
    db = service.db
    rows = db.all("SELECT * FROM outbox WHERE status = 'new' ORDER BY id LIMIT 200")
    blocked: set[int] = set()
    for row in rows:
        chat = row["chat_id"]
        if chat in blocked:
            continue
        if row["next_at"] > service.now():
            blocked.add(chat)
            continue
        try:
            await telegram.call(row["method"], json.loads(row["payload"]))
        except TelegramError as e:
            attempts = row["attempts"] + 1
            permanent = e.code in (400, 403) or attempts >= 30
            delay = e.retry_after or min(2 ** min(attempts, 9), 300)
            db.run(
                "UPDATE outbox SET status = ?, attempts = ?, next_at = ? WHERE id = ?",
                "failed" if permanent else "new", attempts, service.now() + delay, row["id"],
            )
            log.warning("Сообщение для %s не отправлено: %s", chat, e)
            if not permanent:
                blocked.add(chat)
        else:
            db.run("UPDATE outbox SET status = 'sent' WHERE id = ?", row["id"])
        if pause:
            await asyncio.sleep(pause)
    db.run("DELETE FROM outbox WHERE status != 'new' AND created_at < ?",
           service.now() - 7 * 86400)
