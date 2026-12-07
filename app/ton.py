"""Адреса TON и чтение входящих переводов через TON Center API v3."""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

import requests

_RAW = re.compile(r"^(0|-1):[0-9a-fA-F]{64}$")
_FRIENDLY = re.compile(r"^[A-Za-z0-9+/_-]{48}$")


def crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def normalize_address(address: str) -> str:
    """Проверяет адрес (включая контрольную сумму) и возвращает вид 0:hex."""
    address = (address or "").strip()
    if _RAW.match(address):
        wc, h = address.split(":")
        return f"{wc}:{h.lower()}"
    if not _FRIENDLY.match(address):
        raise ValueError("Это не похоже на TON-адрес. Скопируйте его из кошелька целиком")
    try:
        data = base64.b64decode(address.replace("-", "+").replace("_", "/"), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Адрес повреждён, скопируйте его ещё раз") from None
    if len(data) != 36 or crc16(data[:34]) != int.from_bytes(data[34:], "big"):
        raise ValueError("В адресе ошибка (не сходится контрольная сумма)")
    tag, wc = data[0], data[1]
    if tag & 0x80:
        raise ValueError("Это адрес тестовой сети, нужен обычный")
    if tag not in (0x11, 0x51) or wc not in (0x00, 0xFF):
        raise ValueError("Неподдерживаемый тип адреса")
    return f"{0 if wc == 0 else -1}:{data[2:34].hex()}"


def comment_from_boc(body_b64: str) -> str | None:
    """Достаёт текстовый комментарий из корневой ячейки (запасной разбор,
    если API не прислал уже расшифрованный текст)."""
    try:
        raw = base64.b64decode(body_b64)
        if raw[:4] != bytes.fromhex("b5ee9c72"):
            return None
        flags, off_size = raw[4], raw[5]
        size = flags & 0x07
        pos = 6

        def read(n: int) -> int:
            nonlocal pos
            value = int.from_bytes(raw[pos : pos + n], "big")
            pos += n
            return value

        cells = read(size)
        roots = read(size)
        read(size)          # absent
        read(off_size)      # общий размер ячеек
        root = [read(size) for _ in range(roots)][0]
        if flags & 0x80:    # есть индекс
            pos += cells * off_size
        for i in range(cells):
            d1, d2 = raw[pos], raw[pos + 1]
            pos += 2
            length = (d2 + 1) // 2
            data = raw[pos : pos + length]
            pos += length + (d1 & 0x07) * size
            if i == root:
                if d2 % 2 or len(data) < 4 or data[:4] != b"\x00\x00\x00\x00":
                    return None
                return data[4:].decode("utf-8")
    except (ValueError, IndexError, binascii.Error, UnicodeDecodeError):
        return None
    return None


@dataclass
class Incoming:
    tx_hash: str
    lt: int
    source: str
    amount: int
    comment: str


def parse_incoming(tx: dict) -> Incoming | None:
    """Возвращает перевод, только если монеты действительно остались на кошельке."""
    msg = tx.get("in_msg") or {}
    source = msg.get("source")
    if not source or tx.get("emulated"):
        return None
    if tx.get("finality") in ("pending", "confirmed"):
        return None
    if msg.get("bounced"):          # вернувшийся к нам же собственный перевод
        return None
    description = tx.get("description") or {}
    if msg.get("bounce") and description.get("aborted"):
        return None                 # перевод отскочил отправителю
    if any(out.get("bounced") for out in tx.get("out_msgs") or []):
        return None
    try:
        amount = int(msg.get("value") or 0)
        lt = int(tx["lt"])
        tx_hash = tx["hash"]
    except (KeyError, TypeError, ValueError):
        return None
    if amount <= 0:
        return None

    content = msg.get("message_content") or {}
    decoded = content.get("decoded") or {}
    comment = None
    if decoded.get("type") == "text_comment":
        comment = decoded.get("comment")
    if comment is None and content.get("body"):
        comment = comment_from_boc(content["body"])
    return Incoming(tx_hash, lt, source, amount, (comment or "").strip()[:200])


class TonCenter:
    PAGE = 100

    def __init__(self, base_url: str, api_key: str = ""):
        self.base_url = base_url
        self.api_key = api_key

    def transactions(self, address: str, *, start_lt: int | None, start_utime: int | None,
                     offset: int = 0) -> list[dict]:
        params: dict = {"account": address, "sort": "asc", "limit": self.PAGE, "offset": offset}
        if start_lt is not None:
            params["start_lt"] = start_lt
        elif start_utime is not None:
            params["start_utime"] = start_utime
        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        response = requests.get(
            f"{self.base_url}/transactions", params=params, headers=headers, timeout=20
        )
        response.raise_for_status()
        return response.json()["transactions"]
