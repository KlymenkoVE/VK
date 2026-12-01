"""Точка входу програми «Ранковий розбір» для Home Assistant."""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp
from aiohttp import web

import settings as cfg
from agent import Agent
from botapi import BotAPI
from chatlog import ChatLog
from classify import Classifier
from service import Service
from sharepoint import SharePoint
from tg_reader import TelegramReader
from web import make_app

PORT = 8099


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Бібліотеки не повинні писати в журнал адреси з токеном бота чи вміст запитів.
    for noisy in ("telethon", "aiohttp.access", "httpx", "httpx2", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    log = logging.getLogger("main")

    os.umask(0o077)  # сеанс Telegram і стан — лише для власника файлів
    s = cfg.load()
    cfg.DATA_DIR.mkdir(parents=True, exist_ok=True)
    log.info("Ранковий розбір %s; не заповнено: %s", cfg.VERSION, ", ".join(s.missing()) or "нічого")

    reader = TelegramReader(cfg.DATA_DIR / "telegram", s.telegram_api_id, s.telegram_api_hash) if s.telegram_ready else None

    def make_classifier():
        if not s.anthropic_api_key:
            return None
        return Classifier(s.anthropic_api_key, s.model, s.effort, s.about_me)

    def make_agent(tz):
        if not s.anthropic_api_key or not reader:
            return None
        return Agent.create(s.anthropic_api_key, s.model, s.agent_effort, s.about_me, reader, tz)

    async with aiohttp.ClientSession() as http:
        bot = BotAPI(s.bot_token, http) if s.bot_token else None
        service = Service(s, cfg.DATA_DIR, reader, bot, make_classifier, agent_factory=make_agent)
        if s.export_enabled:
            sp = SharePoint(http, s.ms_tenant_id, s.ms_client_id, s.ms_client_secret, s.sharepoint_site)
            service.chatlog = ChatLog(s, reader, sp, service.state, service.tz)
        try:
            await service.refresh_owner()
        except Exception as e:  # noqa: BLE001 — без мережі програма все одно має відкрити сторінку
            log.warning("Telegram поки недоступний: %s", type(e).__name__)

        runner = web.AppRunner(make_app(service), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        log.info("Сторінка програми працює (через Home Assistant)")

        await asyncio.gather(service.scheduler_loop(), service.bot_loop(), service.chatlog_loop())


if __name__ == "__main__":
    asyncio.run(main())
