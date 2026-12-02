from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.types import MenuButtonCommands, MenuButtonWebApp, WebAppInfo
from alembic import command
from alembic.config import Config as AlembicConfig
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telethon import events, types

from .ai import OpenRouter
from .bot import bot_commands, create_router
from .config import Config
from .db import make_engine, make_session_factory
from .repository import Repository
from .service import PRIORITY_CHANNEL, ScoutService
from .telegram import TelegramSource
from .web import start_web_server


async def run() -> None:
    config = Config.from_env()
    logging.basicConfig(level=config.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    Path(config.session_path).parent.mkdir(parents=True, exist_ok=True)
    engine = make_engine(config.database_url)
    alembic_config = AlembicConfig(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    alembic_config.set_main_option("sqlalchemy.url", config.database_url)
    command.upgrade(alembic_config, "head")
    repo = Repository(make_session_factory(engine))
    repo.seed()
    source = TelegramSource(config.telegram_api_id, config.telegram_api_hash, config.session_path, config.telegram_phone)
    bot = Bot(config.bot_token)
    ai = OpenRouter(
        config.openrouter_api_key if config.ai_provider == "openrouter" else config.alternate_api_key,
        config.openrouter_model if config.ai_provider == "openrouter" else config.alternate_model,
        repo, config.daily_cost_limit_usd, config.ai_concurrency,
        config.openrouter_proxy_url if config.ai_provider == "openrouter" else "",
        provider=config.ai_provider, base_url=config.alternate_api_base_url,
        draft_model=config.draft_model,
    )
    service = ScoutService(repo, source, ai, bot, config.owner_id, config.outreach_portfolio_urls)
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(service))
    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Asia/Yekaterinburg"))
    scheduler.add_job(service.monitor_due, "interval", minutes=1, id="monitor", max_instances=1, coalesce=True)
    scheduler.add_job(service.outreach.notify_replies, "interval", seconds=30, id="outreach_replies",
                      max_instances=1, coalesce=True)
    scheduler.add_job(service.outreach.daily_report, "cron", hour=21, minute=0, id="outreach_report",
                      misfire_grace_time=3600)
    initial_monitor = None
    priority_task = None
    discovery_task = None
    web_runner = None
    reader_task = None
    service.source_ready = False
    service.source_error = "Подключаем чтение Telegram"
    priority_wakeup = asyncio.Event()
    updated_channels: set[int] = set()

    async def on_channel_update(event) -> None:
        peer = event.message.peer_id
        if isinstance(peer, types.PeerChannel):
            channel = repo.approved_channel(peer.channel_id)
            if channel and ((channel.username or "").lower() == PRIORITY_CHANNEL or service.outreach.enabled()):
                updated_channels.add(channel.id)
                priority_wakeup.set()

    async def on_owner_message(event) -> None:
        if event.is_private and isinstance(event.message.peer_id, types.PeerUser):
            repo.handle_replies(event.message.peer_id.user_id, event.message.id)

    source.client.add_event_handler(on_owner_message, events.NewMessage(outgoing=True))
    source.client.add_event_handler(on_channel_update, events.NewMessage(incoming=True))
    source.client.add_event_handler(service.outreach.on_reply, events.NewMessage(incoming=True))

    async def priority_loop() -> None:
        while True:
            priority_wakeup.clear()
            affected = updated_channels.copy()
            updated_channels.clear()
            await service.monitor_priority(affected)
            try:
                await asyncio.wait_for(priority_wakeup.wait(), timeout=30)
            except asyncio.TimeoutError:
                pass

    async def discovery_loop() -> None:
        while True:
            try:
                _, _, _, retry = await service.discover()
                delay = max(60, (retry - datetime.now(timezone.utc)).total_seconds()) if retry else 60
            except Exception:
                logging.exception("Цикл поиска чатов прерван; повтор через час")
                delay = 3600
            await asyncio.sleep(delay)

    async def initialize_reader() -> None:
        nonlocal initial_monitor, priority_task, discovery_task
        while True:
            try:
                await asyncio.wait_for(source.start(), timeout=30)
                break
            except RuntimeError:
                service.source_error = "Не удалось подтвердить сессию чтения Telegram; проверь подключение и вход"
                logging.warning("Сессия чтения Telegram не подтверждена; повтор через минуту, без автоматического входа")
                await source.close()
                await asyncio.sleep(60)
            except Exception as exc:
                service.source_error = "Чтение Telegram временно недоступно; повтор через минуту"
                logging.warning("Подключение чтения Telegram: %s; повтор через минуту", type(exc).__name__)
                await source.close()
                await asyncio.sleep(60)
        service.source_ready = True
        service.source_error = ""
        priority_task = asyncio.create_task(priority_loop())
        await source.client.catch_up()
        logging.info("Включено чтение обновлений Telegram и быстрая проверка @%s", PRIORITY_CHANNEL)
        scheduler.start()
        initial_monitor = asyncio.create_task(service.monitor())
        if config.discovery_enabled:
            discovery_task = asyncio.create_task(discovery_loop())
        logging.info("Мониторинг с частотой по результатам каналов; автоматический поиск чатов: %s", config.discovery_enabled)

    try:
        if config.miniapp_enabled:
            if config.miniapp_url:
                repo.set_setting("miniapp_public_url", config.miniapp_url)
            web_runner = await start_web_server(service, config)
        try:
            await bot.set_my_commands(bot_commands())
            menu = (MenuButtonWebApp(text="Открыть Scout", web_app=WebAppInfo(url=config.miniapp_url))
                    if config.miniapp_enabled and config.miniapp_url else MenuButtonCommands())
            await bot.set_chat_menu_button(chat_id=config.owner_id, menu_button=menu)
        except Exception:
            logging.exception("Не удалось обновить меню бота")
        reader_task = asyncio.create_task(initialize_reader())
        await dispatcher.start_polling(bot, handle_signals=True)
    finally:
        if web_runner:
            await web_runner.cleanup()
        for task in (reader_task, priority_task, initial_monitor, discovery_task):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await ai.close()
        await source.close()
        await bot.session.close()
        engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
