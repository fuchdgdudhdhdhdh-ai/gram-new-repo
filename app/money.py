"""Деньги храним только целыми числами: рубли в копейках, GRAM в нано-GRAM."""
from __future__ import annotations

import re

NANO = 1_000_000_000
# Сколько GRAM выдаём по ордеру: округляем вниз до 4 знаков,
# чтобы админ и пользователь видели одно и то же число.
GRAM_STEP = 100_000

_NUMBER = re.compile(r"^\d{1,12}(\.\d+)?$", re.ASCII)
MAX_VALUE = 10**18   # с запасом до предела целого в SQLite (9,2·10^18)
NBSP = " "


def _parse(raw, decimals: int) -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("Введите число")
    text = str(raw).strip().replace(" ", "").replace(NBSP, "").replace(",", ".")
    if not _NUMBER.match(text):
        raise ValueError("Введите число, например 150 или 12,5")
    whole, _, frac = text.partition(".")
    if len(frac) > decimals:
        raise ValueError(f"Не больше {decimals} знаков после запятой")
    value = int(whole) * 10**decimals + int(frac.ljust(decimals, "0") or 0)
    if value <= 0:
        raise ValueError("Сумма должна быть больше нуля")
    if value > MAX_VALUE:
        raise ValueError("Слишком большое число")
    return value


def parse_rub(raw) -> int:
    return _parse(raw, 2)


def parse_gram(raw) -> int:
    return _parse(raw, 9)


def _group(n: int) -> str:
    return f"{n:,}".replace(",", NBSP)


def fmt_rub(kop: int) -> str:
    sign = "-" if kop < 0 else ""
    whole, frac = divmod(abs(kop), 100)
    tail = f",{frac:02d}" if frac else ""
    return f"{sign}{_group(whole)}{tail}"


def fmt_gram(nano: int, places: int = 4) -> str:
    """Округляет вниз, чтобы не показать больше, чем есть."""
    sign = "-" if nano < 0 else ""
    whole, frac = divmod(abs(nano), NANO)
    frac_text = f"{frac:09d}"[:places].rstrip("0")
    tail = f",{frac_text}" if frac_text else ""
    return f"{sign}{_group(whole)}{tail}"


def plain_gram(nano: int) -> str:
    """Точное значение без пробелов — для кнопки «Всё» и копирования."""
    whole, frac = divmod(nano, NANO)
    tail = f".{frac:09d}".rstrip("0") if frac else ""
    return f"{whole}{tail}"


def payout_kop(nano: int, rate_kop: int) -> int:
    return nano * rate_kop // NANO


def gram_for_rub(amount_kop: int, rate_kop: int) -> int:
    return amount_kop * NANO // rate_kop // GRAM_STEP * GRAM_STEP
