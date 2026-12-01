"""Мінімальний клієнт Telegram Bot API для особистого бота (зведення, відповіді агента, картки).

Токен бота є в адресі запиту, тому помилки тут переписуються без адреси —
щоб токен ніколи не потрапив у журнал.
"""
from __future__ import annotations

import asyncio
import json

import aiohttp

API = "https://api.telegram.org/bot{token}/{method}"


class BotError(Exception):
    def __init__(self, method: str, description: str, code: int | None = None):
        super().__init__(f"{method}: {description}")
        self.code = code


class BotAPI:
    def __init__(self, token: str, http: aiohttp.ClientSession):
        self._token = token
        self._http = http

    async def call(self, method: str, params: dict | None = None, http_timeout: float = 30):
        payload = {}
        for k, v in (params or {}).items():
            if v is None:
                continue
            payload[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
        try:
            async with self._http.post(
                API.format(token=self._token, method=method),
                data=payload,
                timeout=aiohttp.ClientTimeout(total=http_timeout),
            ) as r:
                data = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise BotError(method, type(e).__name__) from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = data.get("description", "невідома помилка") if isinstance(data, dict) else "невідома помилка"
            code = data.get("error_code") if isinstance(data, dict) else None
            raise BotError(method, str(desc), code)
        return data.get("result")

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def send(self, chat_id: int, text: str, keyboard: dict | None = None, html: bool = True) -> int:
        res = await self.call("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML" if html else None,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": keyboard,
        })
        return res["message_id"]

    async def edit_text(self, chat_id: int, message_id: int, text: str, keyboard: dict | None = None) -> None:
        try:
            await self.call("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
                "reply_markup": keyboard or {"inline_keyboard": []},
            })
        except BotError as e:
            if "not modified" not in str(e):
                raise

    async def typing(self, chat_id: int) -> None:
        await self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    async def edit_markup(self, chat_id: int, message_id: int, keyboard: dict | None) -> None:
        try:
            await self.call("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": keyboard or {"inline_keyboard": []},
            })
        except BotError as e:
            if "not modified" not in str(e):
                raise

    async def answer(self, callback_id: str, text: str = "") -> None:
        await self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text or None})

    async def updates(self, offset: int | None, wait: int = 50) -> list[dict]:
        res = await self.call(
            "getUpdates",
            {"timeout": wait, "offset": offset, "allowed_updates": ["message", "callback_query"]},
            http_timeout=wait + 15,
        )
        return res or []
