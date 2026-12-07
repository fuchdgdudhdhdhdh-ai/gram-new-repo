"""Настройки из переменных окружения (на Render — вкладка Environment)."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from .money import parse_gram, parse_rub
from .ton import normalize_address

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    pass


@dataclass
class Config:
    bot_token: str
    admin_ids: tuple[int, ...]
    deposit_address: str
    public_url: str = ""
    db_path: str = "data/bot.db"
    database_url: str = ""                  # PostgreSQL; если пусто, берётся SQLite из db_path
    toncenter_url: str = "https://toncenter.com/api/v3"
    toncenter_api_key: str = ""
    support_username: str = ""
    support_forum_chat_id: int = 0
    miniapp_short: str = ""
    backup_hours: int = 12
    self_ping: bool = True
    webhook_secret: str = ""

    default_sell_rate: int = 80_00          # копеек за 1 GRAM
    min_sell: int = 1_000_000_000           # в нано-GRAM
    min_buy: int = 300_00                   # в копейках
    max_buy: int = 500_000_00

    offer_ttl: int = 15 * 60                # сколько ордер ждёт ответа
    requisites_ttl: int = 30 * 60           # сколько ждём реквизиты от админа
    pay_ttl: int = 20 * 60                  # время на оплату
    deposit_poll: int = 15

    def __post_init__(self):
        # пустой секрет вебхука нельзя: тогда его "проходит" любой запрос
        if not self.webhook_secret:
            self.webhook_secret = hashlib.sha256(
                f"webhook:{self.bot_token}".encode()).hexdigest()[:48]

    @property
    def has_https(self) -> bool:
        return self.public_url.startswith("https://")


def _int(env: dict, name: str, default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} должно быть целым числом, а не {raw!r}") from None
    if value <= 0:
        raise ConfigError(f"{name} должно быть больше нуля")
    return value


def load_config(env: dict | None = None) -> Config:
    env = dict(os.environ if env is None else env)

    token = env.get("BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("Не задан BOT_TOKEN (токен от @BotFather)")

    raw_admins = env.get("ADMIN_IDS", "").replace(" ", "")
    try:
        admins = tuple(int(x) for x in raw_admins.split(",") if x)
    except ValueError:
        raise ConfigError("ADMIN_IDS — это числовые Telegram ID через запятую") from None
    if not admins:
        raise ConfigError("Не задан ADMIN_IDS (ваш Telegram ID, можно узнать у @userinfobot)")

    address = env.get("DEPOSIT_ADDRESS", "").strip()
    if not address:
        raise ConfigError("Не задан DEPOSIT_ADDRESS (кошелёк, куда пользователи шлют GRAM)")
    try:
        normalize_address(address)
    except ValueError as e:
        raise ConfigError(f"DEPOSIT_ADDRESS неверный: {e}") from None

    database_url = env.get("DATABASE_URL", "").strip()
    if database_url and not database_url.startswith(("postgres://", "postgresql://")):
        raise ConfigError("DATABASE_URL должен начинаться с postgresql:// "
                          "(скопируйте Internal Database URL из Render)")

    db_path = env.get("DB_PATH", "").strip()
    if not db_path:
        disk = Path("/var/data")
        if disk.is_dir() and os.access(disk, os.W_OK):
            db_path = str(disk / "bot.db")
        else:
            db_path = str(ROOT / "data" / "bot.db")

    public_url = (env.get("PUBLIC_URL") or env.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    secret = env.get("WEBHOOK_SECRET", "").strip() or hashlib.sha256(
        f"webhook:{token}".encode()
    ).hexdigest()[:48]

    cfg = Config(
        bot_token=token,
        admin_ids=admins,
        deposit_address=address,
        public_url=public_url,
        db_path=db_path,
        database_url=database_url,
        toncenter_url=(env.get("TONCENTER_URL") or "https://toncenter.com/api/v3").rstrip("/"),
        toncenter_api_key=env.get("TONCENTER_API_KEY", "").strip(),
        support_username=env.get("SUPPORT_USERNAME", "").strip().lstrip("@"),
        support_forum_chat_id=int(env.get("SUPPORT_FORUM_CHAT_ID", "0") or 0),
        miniapp_short=env.get("MINIAPP_SHORT_NAME", "").strip().strip("/"),
        backup_hours=int(env.get("BACKUP_HOURS", "12") or 0) if env.get("BACKUP_HOURS", "12").strip().isdigit() else 12,
        self_ping=env.get("SELF_PING", "1").strip() != "0",
        webhook_secret=secret,
        offer_ttl=_int(env, "OFFER_TTL_MIN", 15) * 60,
        requisites_ttl=_int(env, "REQUISITES_TTL_MIN", 30) * 60,
        pay_ttl=_int(env, "PAY_TTL_MIN", 20) * 60,
        deposit_poll=_int(env, "DEPOSIT_POLL_SEC", 15),
    )
    try:
        if env.get("SELL_RATE"):
            cfg.default_sell_rate = parse_rub(env["SELL_RATE"])
        if env.get("MIN_SELL_GRAM"):
            cfg.min_sell = parse_gram(env["MIN_SELL_GRAM"])
        if env.get("MIN_BUY_RUB"):
            cfg.min_buy = parse_rub(env["MIN_BUY_RUB"])
        if env.get("MAX_BUY_RUB"):
            cfg.max_buy = parse_rub(env["MAX_BUY_RUB"])
    except ValueError as e:
        raise ConfigError(f"Ошибка в сумме или курсе: {e}") from None
    return cfg
