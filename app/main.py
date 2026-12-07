"""Точка входа: веб-сервер, вебхук Telegram и фоновые задачи."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import hashlib
import hmac
import logging
import os
import tempfile
from pathlib import Path

import requests
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .api import make_routes
from .bot import Bot
from .config import ROOT, Config, ConfigError, load_config
from .db import open_database
from .deposits import deposit_loop
from .services import Service
from .telegram import Telegram, TelegramError, flush_outbox
from .ton import TonCenter

log = logging.getLogger("main")
WEBAPP = ROOT / "webapp"


def _version() -> str:
    newest = max((p.stat().st_mtime for p in WEBAPP.rglob("*") if p.is_file()), default=0)
    return str(int(newest))


def _backup_file(db) -> Path:
    out = Path(tempfile.gettempdir()) / db.backup_name
    out.unlink(missing_ok=True)
    db.backup_to(out)
    return out


def _send_backup(token: str, chat_id: int, path: Path, caption: str) -> None:
    with open(path, "rb") as fh:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat_id, "caption": caption},
            files={"document": (path.name, fh)},
            timeout=120,
        )
    if not response.ok:
        raise RuntimeError(f"sendDocument {response.status_code}")


def create_app(config: Config | None = None, *, background: bool = True,
               telegram: Telegram | None = None) -> Starlette:
    config = config or load_config()
    db = open_database(config.database_url or config.db_path)
    service = Service(db, config)
    telegram = telegram or Telegram(config.bot_token)
    bot = Bot(service, telegram)
    ton = TonCenter(config.toncenter_url, config.toncenter_api_key)

    outbox_event = asyncio.Event()
    wake = outbox_event.set
    service.on_notify = wake
    seen: collections.deque[int] = collections.deque(maxlen=2000)

    # ---------- фоновые задачи ----------

    async def sender():
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(outbox_event.wait(), 2)
            outbox_event.clear()
            try:
                await flush_outbox(service, telegram)
            except Exception:                    # noqa: BLE001
                log.exception("Сбой отправки уведомлений")

    async def ticker():
        while True:
            try:
                service.tick()
            except Exception:                    # noqa: BLE001
                log.exception("Сбой таймеров")
            await asyncio.sleep(20)

    async def backups():
        hours = config.backup_hours
        if hours <= 0:
            return
        await asyncio.sleep(60)
        while True:
            try:
                path = await asyncio.to_thread(_backup_file, db)
                await asyncio.to_thread(
                    _send_backup, config.bot_token, config.admin_ids[0], path,
                    "Резервная копия базы. Храните её приватно: внутри данные клиентов.")
            except Exception as e:               # noqa: BLE001
                log.warning("Резервная копия не отправлена: %s", type(e).__name__)
            await asyncio.sleep(hours * 3600)

    async def keep_awake():
        """Бесплатный тариф Render засыпает через 15 минут без запросов."""
        url = f"{config.public_url}/health"
        while True:
            await asyncio.sleep(600)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(requests.get, url, timeout=20)

    async def setup_telegram():
        me = await telegram.call("getMe")
        service.bot_username = me["username"]
        if not config.has_https:
            log.error("PUBLIC_URL не задан или не https — вебхук и кнопка приложения не заработают")
            return
        await telegram.call("setWebhook", {
            "url": f"{config.public_url}/tg/{config.webhook_secret}",
            "secret_token": config.webhook_secret,
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
        })
        await telegram.call("setChatMenuButton", {"menu_button": {
            "type": "web_app", "text": "Открыть",
            "web_app": {"url": f"{config.public_url}/"}}})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        tasks: list[asyncio.Task] = []
        if background:
            try:
                await setup_telegram()
            except TelegramError as e:
                log.error("Telegram не принял настройки: %s", e)
            tasks = [asyncio.create_task(c) for c in
                     (sender(), ticker(), deposit_loop(service, ton), backups())]
            if config.self_ping and config.has_https:
                tasks.append(asyncio.create_task(keep_awake()))
            service.notify_admins("🟢 Бот запущен.")
            if (os.environ.get("RENDER") and not config.database_url
                    and not config.db_path.startswith("/var/data")):
                log.error("DATABASE_URL не задан, база лежит во временном файле: %s", config.db_path)
                service.notify_admins(
                    "⚠️ <b>Не задана переменная DATABASE_URL.</b> База лежит во временном файле: "
                    "при следующем перезапуске балансы и заявки пропадут. Создайте PostgreSQL "
                    "на Render и вставьте его Internal Database URL в Environment.")
            wake()
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            db.close()

    # ---------- маршруты ----------

    async def webhook(request: Request):
        given = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not hmac.compare_digest(given, config.webhook_secret):
            return Response(status_code=403)
        try:
            update = await request.json()
            update_id = update.get("update_id")
            if update_id in seen:
                return Response(status_code=200)
            seen.append(update_id)
            await bot.handle(update)
        except Exception:                        # noqa: BLE001
            log.exception("Ошибка обработки обновления")   # 200, иначе Telegram будет повторять
        wake()
        return Response(status_code=200)

    version = _version()
    index_html = (WEBAPP / "index.html").read_text("utf-8") if (WEBAPP / "index.html").exists() else ""

    async def index(request: Request):
        return HTMLResponse(index_html.replace("__V__", version),
                            headers={"Cache-Control": "no-store"})

    async def health(request: Request):
        return PlainTextResponse("ok")

    routes = [
        Route("/", index),
        Route("/health", health),
        Route(f"/tg/{config.webhook_secret}", webhook, methods=["POST"]),
        *make_routes(service, config.bot_token, wake, telegram),
        Mount("/assets", StaticFiles(directory=WEBAPP / "assets", check_dir=False)),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.service = service
    app.state.bot = bot
    return app


def build() -> Starlette:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return create_app()
    except ConfigError as e:
        raise SystemExit(f"\nОшибка настройки: {e}\n")
