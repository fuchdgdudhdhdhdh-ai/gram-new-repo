"""Поиск входящих переводов на кошелёк и зачисление на баланс."""
from __future__ import annotations

import asyncio
import functools
import json
import logging

from .ton import TonCenter, parse_incoming

log = logging.getLogger("deposits")
# сколько ещё досматривать старый кошелёк: TON Center показывает переводы с задержкой
OLD_WALLET_GRACE = 10 * 60


def _settled(tx: dict) -> bool:
    return not tx.get("emulated") and tx.get("finality") not in ("pending", "confirmed")


async def poll_once(service, fetch) -> int:
    """Один проход. Возвращает число зачисленных переводов.

    fetch(start_lt=..., start_utime=...) — обычная функция, она вызывается в
    отдельном потоке (сеть), а вся работа с базой остаётся в основном потоке.

    Курсор (lt последней обработанной транзакции) хранится в базе: после
    перезапуска ничего не теряется и не зачисляется дважды (хеш уникален)."""
    db = service.db
    if db.get("deposit_started") is None:
        db.put("deposit_started", service.now())
    started = int(db.get("deposit_started"))
    address = service.deposit_address()
    credited = 0
    for _ in range(20):                      # не больше 2000 транзакций за проход
        cursor = db.get("deposit_lt")
        txs = await asyncio.to_thread(
            fetch, start_lt=int(cursor) if cursor is not None else None, start_utime=started
        )
        if not txs or service.deposit_address() != address:
            break                            # адрес сменили, пока шёл запрос
        for tx in txs:
            if not _settled(tx):
                return credited              # ждём финализации, курсор не двигаем
            incoming = parse_incoming(tx)
            if incoming and service.add_deposit(incoming):
                credited += 1
            db.put("deposit_lt", int(tx["lt"]) + 1)
        if len(txs) < TonCenter.PAGE:
            break
    return credited


async def poll_old(service, fetch) -> int:
    """Досматривает прежние кошельки: зачисляет только то, что отправлено до смены адреса.

    fetch(address, start_lt=..., start_utime=...)."""
    db = service.db
    credited = 0
    for entry in json.loads(db.get("deposit_old") or "[]"):
        lt = entry["lt"]
        complete = False
        for _ in range(20):
            txs = await asyncio.to_thread(
                fetch, entry["address"], start_lt=lt, start_utime=entry["started"]
            )
            waiting = past = False
            for tx in txs:
                past = int(tx["now"]) > entry["until"]
                waiting = not past and not _settled(tx)
                if past or waiting:
                    break
                incoming = parse_incoming(tx)
                if incoming and service.add_deposit(incoming):
                    credited += 1
                lt = int(tx["lt"]) + 1
            if waiting:
                break
            if past or len(txs) < TonCenter.PAGE:
                complete = True
                break
        # список перечитываем: пока шёл запрос, админ мог сменить адрес ещё раз
        queue = json.loads(db.get("deposit_old") or "[]")
        key = (entry["address"], entry["until"])
        for i, item in enumerate(queue):
            if (item["address"], item["until"]) == key:
                if complete and service.now() >= entry["until"] + OLD_WALLET_GRACE:
                    del queue[i]
                else:
                    item["lt"] = lt
                db.put("deposit_old", json.dumps(queue))
                break
    return credited


async def deposit_loop(service, ton: TonCenter) -> None:
    base = service.config.deposit_poll
    failures = 0
    while True:
        try:
            address = service.deposit_address()
            await poll_once(service, functools.partial(ton.transactions, address))
            await poll_old(service, ton.transactions)
            failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:               # noqa: BLE001 — цикл не должен умирать
            failures += 1
            log.warning("Не удалось проверить пополнения (%s): %s", failures, type(e).__name__)
            if failures == 8:
                service.notify_admins(
                    "⚠️ Бот не может проверить пополнения уже несколько минут "
                    "(ошибка запроса к TON Center). Переводы будут учтены, "
                    "как только связь восстановится."
                )
        await asyncio.sleep(min(base * (1 + failures), 120))
