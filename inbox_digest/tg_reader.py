"""Читання Telegram власника через офіційний API (Telethon).

Навмисно вміє лише: увійти, прочитати непрочитане, позначити прочитаним, вийти.
Надсилати повідомлення від імені власника цей модуль не вміє і не повинен.
Читання через API не ставить позначок «прочитано» — їх ставить лише mark_read().
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, errors, types, utils

from model import ChatUnread, Msg
from settings import VERSION

TEXT_LIMIT = 500


class LoginError(Exception):
    """Помилка входу з поясненням українською для сторінки програми."""


def kind_of(dialog) -> str:
    ent = dialog.entity
    if isinstance(ent, types.User):
        return "bot" if ent.bot else "private"
    if dialog.is_group:
        return "group"
    if dialog.is_channel:
        return "channel"
    return "group"


def _priority(item) -> tuple:
    dialog, kind = item
    order = {"private": 0, "bot": 3, "group": 1, "channel": 4}[kind]
    muted = _is_muted(dialog)
    return (
        0 if dialog.unread_mentions_count else 1,
        order + (2 if muted else 0),
        -(dialog.date.timestamp() if dialog.date else 0),
    )


def _is_muted(dialog) -> bool:
    ns = getattr(dialog.dialog, "notify_settings", None)
    until = getattr(ns, "mute_until", None)
    if isinstance(until, datetime):
        return until > datetime.now(timezone.utc)
    if isinstance(until, int):
        return until > datetime.now(timezone.utc).timestamp()
    return False


def media_label(m) -> str:
    if getattr(m, "voice", None):
        dur = getattr(getattr(m, "file", None), "duration", None)
        return f"голосове {int(dur)} с" if dur else "голосове"
    if getattr(m, "video_note", None):
        return "відеокружок"
    if getattr(m, "photo", None):
        return "фото"
    if getattr(m, "video", None):
        return "відео"
    if getattr(m, "sticker", None):
        return "стікер"
    if getattr(m, "gif", None):
        return "GIF"
    if getattr(m, "poll", None):
        return "опитування"
    if getattr(m, "geo", None):
        return "геопозиція"
    if getattr(m, "contact", None):
        return "контакт"
    if getattr(m, "document", None):
        name = getattr(getattr(m, "file", None), "name", None)
        return f"файл {name}" if name else "файл"
    if getattr(m, "media", None):
        return "вкладення"
    return ""


def render(m) -> Msg:
    text = (getattr(m, "message", None) or "").strip()
    label = media_label(m)
    if getattr(m, "fwd_from", None):
        label = ("переслано, " + label) if label else "переслано"
    if label:
        text = f"[{label}] {text}".strip()
    sender = getattr(m, "sender", None)
    name = utils.get_display_name(sender) if sender else (getattr(m, "post_author", None) or "")
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT] + "…"
    return Msg(id=m.id, date=m.date, sender=name or "", text=text, mentions_me=bool(getattr(m, "mentioned", False)))


class TelegramReader:
    def __init__(self, session_path: Path, api_id: int, api_hash: str):
        self._client = TelegramClient(
            str(session_path),
            api_id,
            api_hash,
            device_model="Home Assistant",
            system_version="Ранковий розбір",
            app_version=VERSION,
            lang_code="uk",
            flood_sleep_threshold=120,
        )
        self._pending_phone: str | None = None
        self._pending_hash: str | None = None

    # --- з'єднання й вхід ---
    async def connect(self) -> None:
        if not self._client.is_connected():
            await self._client.connect()

    async def disconnect(self) -> None:
        await self._client.disconnect()

    async def is_authorized(self) -> bool:
        await self.connect()
        return await self._client.is_user_authorized()

    async def me(self) -> tuple[int, str]:
        user = await self._client.get_me()
        return user.id, utils.get_display_name(user)

    @property
    def waiting_for(self) -> str:
        """Що зараз чекає форма входу: phone | code | password."""
        if self._pending_hash == "password":
            return "password"
        if self._pending_hash:
            return "code"
        return "phone"

    async def send_code(self, phone: str) -> None:
        await self.connect()
        phone = "".join(ch for ch in phone if ch.isdigit() or ch == "+")
        try:
            sent = await self._client.send_code_request(phone)
        except errors.PhoneNumberInvalidError as e:
            raise LoginError("Telegram не приймає цей номер. Перевірте формат: +380…") from e
        except errors.FloodWaitError as e:
            raise LoginError(f"Telegram просить зачекати {e.seconds} с перед новою спробою.") from e
        self._pending_phone = phone
        self._pending_hash = sent.phone_code_hash

    async def sign_in_code(self, code: str) -> bool:
        """True — увійшли; False — потрібен пароль двоетапної перевірки."""
        if not self._pending_phone or not self._pending_hash or self._pending_hash == "password":
            raise LoginError("Спершу введіть номер телефону.")
        code = "".join(ch for ch in code if ch.isdigit())
        try:
            await self._client.sign_in(phone=self._pending_phone, code=code, phone_code_hash=self._pending_hash)
        except errors.SessionPasswordNeededError:
            self._pending_hash = "password"
            return False
        except errors.PhoneCodeInvalidError as e:
            raise LoginError("Код не підходить. Спробуйте ще раз.") from e
        except errors.PhoneCodeExpiredError as e:
            self._reset_login()
            raise LoginError("Код застарів. Почніть спочатку з номера.") from e
        self._reset_login()
        return True

    async def sign_in_password(self, password: str) -> None:
        if self._pending_hash != "password":
            raise LoginError("Спершу введіть номер і код.")
        try:
            await self._client.sign_in(password=password)
        except errors.PasswordHashInvalidError as e:
            raise LoginError("Пароль двоетапної перевірки не підходить.") from e
        self._reset_login()

    def _reset_login(self) -> None:
        self._pending_phone = None
        self._pending_hash = None

    async def log_out(self) -> None:
        await self.connect()
        await self._client.log_out()
        self._reset_login()

    # --- читання ---
    async def collect(self, *, include_archived: bool, max_chats: int, per_chat: int) -> list[ChatUnread]:
        await self.connect()
        found = []
        async for d in self._client.iter_dialogs(archived=None if include_archived else False):
            unread_mark = bool(getattr(d.dialog, "unread_mark", False))
            if d.unread_count <= 0 and d.unread_mentions_count <= 0 and not unread_mark:
                continue
            if isinstance(d.entity, types.User) and d.entity.is_self:
                continue
            found.append((d, kind_of(d)))
        found.sort(key=_priority)

        chats: list[ChatUnread] = []
        for d, kind in found[:max_chats]:
            limit = min(per_chat, 5) if kind == "channel" else per_chat
            read_max = getattr(d.dialog, "read_inbox_max_id", 0) or 0
            msgs = []
            if d.unread_count > 0:
                async for m in self._client.iter_messages(d.input_entity, limit=limit, min_id=read_max):
                    if getattr(m, "out", False):
                        continue
                    msgs.append(render(m))
            msgs.reverse()
            ent = d.entity
            newest = getattr(d.message, "id", 0) or (msgs[-1].id if msgs else read_max)
            chats.append(
                ChatUnread(
                    chat_id=d.id,
                    title=d.name or "Без назви",
                    kind=kind,
                    unread=d.unread_count,
                    mentions=d.unread_mentions_count,
                    muted=_is_muted(d),
                    max_id=newest,
                    username=getattr(ent, "username", None),
                    channel_id=ent.id if isinstance(ent, types.Channel) else None,
                    messages=msgs,
                    marked_unread=bool(getattr(d.dialog, "unread_mark", False)),
                )
            )
        return chats

    async def mark_read(self, chat_id: int, max_id: int) -> bool:
        await self.connect()
        entity = await self._client.get_input_entity(chat_id)
        return bool(await self._client.send_read_acknowledge(entity, max_id=max_id, clear_mentions=True))
