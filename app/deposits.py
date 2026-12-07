"""Поиск входящих переводов на кошелёк и зачисление на баланс."""
from __future__ import annotations

import asyncio
import logging

from .ton import TonCenter, parse_incoming

log = logging.getLogger("deposits")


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
    credited = 0
    for _ in range(20):                      # не больше 2000 транзакций за проход
        cursor = db.get("deposit_lt")
        txs = await asyncio.to_thread(
            fetch, start_lt=int(cursor) if cursor is not None else None, start_utime=started
        )
        if not txs:
            break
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


async def deposit_loop(service, ton: TonCenter) -> None:
    address = service.config.deposit_address

    def fetch(**kw):
        return ton.transactions(address, **kw)

    base = service.config.deposit_poll
    failures = 0
    while True:
        try:
            await poll_once(service, fetch)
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
