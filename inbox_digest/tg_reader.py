"""Робота з Telegram власника через офіційний API (Telethon).

Вміє: увійти, прочитати непрочитане й історію, шукати, позначити прочитаним, вийти.
Читання через API не ставить позначок «прочитано» — їх ставить лише mark_read().
Надіслати повідомлення може лише send() — і програма викликає його тільки після того,
як власник натиснув «Надіслати» на картці чернетки в боті. Агент сам його не викликає.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, errors, types, utils

from model import ChatInfo, ChatUnread, Msg
from settings import VERSION

TEXT_LIMIT = 500
DIALOGS_TTL = 60  # с — як довго тримати список чатів для агента без перечитування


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


def render(m, limit: int = TEXT_LIMIT) -> Msg:
    text = (getattr(m, "message", None) or "").strip()
    label = media_label(m)
    if getattr(m, "fwd_from", None):
        label = ("переслано, " + label) if label else "переслано"
    if label:
        text = f"[{label}] {text}".strip()
    out = bool(getattr(m, "out", False))
    sender = getattr(m, "sender", None)
    name = "Я" if out else (utils.get_display_name(sender) if sender else (getattr(m, "post_author", None) or ""))
    if limit and len(text) > limit:
        text = text[:limit] + "…"
    reply = getattr(m, "reply_to", None)
    reply_to = getattr(reply, "reply_to_msg_id", None) if reply else None
    return Msg(id=m.id, date=m.date, sender=name or "", text=text,
               mentions_me=bool(getattr(m, "mentioned", False)), out=out, reply_to=reply_to)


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
            receive_updates=False,  # потік оновлень програмі не потрібен: вона лише читає на запит
        )
        self._pending_phone: str | None = None
        self._pending_hash: str | None = None
        self._dialogs: dict[int, tuple[ChatInfo, object]] = {}
        self._dialogs_at = 0.0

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

    # --- для агента: список чатів, історія, пошук ---
    async def chats(self, refresh: bool = False) -> list[ChatInfo]:
        """Усі діалоги власника (разом з архівом); список кешується на DIALOGS_TTL секунд."""
        await self.connect()
        if refresh or not self._dialogs or time.monotonic() - self._dialogs_at > DIALOGS_TTL:
            found: dict[int, tuple[ChatInfo, object]] = {}
            async for d in self._client.iter_dialogs():
                ent = d.entity
                if isinstance(ent, types.User) and ent.is_self:
                    continue
                dlg = d.dialog
                found[d.id] = (
                    ChatInfo(
                        chat_id=d.id,
                        title=d.name or "Без назви",
                        kind=kind_of(d),
                        unread=d.unread_count,
                        mentions=d.unread_mentions_count,
                        muted=_is_muted(d),
                        archived=getattr(d, "folder_id", None) == 1,
                        username=getattr(ent, "username", None),
                        channel_id=ent.id if isinstance(ent, types.Channel) else None,
                        last_date=d.date,
                        top_id=getattr(d.message, "id", 0) or 0,
                        read_inbox_max_id=getattr(dlg, "read_inbox_max_id", 0) or 0,
                        read_outbox_max_id=getattr(dlg, "read_outbox_max_id", 0) or 0,
                    ),
                    d.input_entity,
                )
            self._dialogs = found
            self._dialogs_at = time.monotonic()
        return [info for info, _ in self._dialogs.values()]

    async def chat(self, chat_id: int, refresh: bool = False) -> ChatInfo | None:
        await self.chats(refresh=refresh)
        item = self._dialogs.get(chat_id)
        return item[0] if item else None

    async def _entity(self, chat_id: int):
        if chat_id not in self._dialogs:
            await self.chats(refresh=True)
        item = self._dialogs.get(chat_id)
        if not item:
            raise ValueError("чат не знайдено серед діалогів власника")
        return item[1]

    async def history(self, chat_id: int, limit: int = 30, before: datetime | None = None,
                      after: datetime | None = None) -> list[Msg]:
        """Повідомлення чату від старіших до новіших. Не позначає прочитаним."""
        ent = await self._entity(chat_id)
        if after:
            msgs = [render(m, 1000) async for m in self._client.iter_messages(
                ent, limit=limit, offset_date=after, reverse=True)]
        else:
            msgs = [render(m, 1000) async for m in self._client.iter_messages(ent, limit=limit, offset_date=before)]
            msgs.reverse()
        return msgs

    async def search(self, query: str, chat_id: int | None = None, limit: int = 20,
                     since: datetime | None = None) -> list[tuple[int, str, Msg]]:
        """Пошук за словами — в одному чаті або в усіх. Повертає (chat_id, назва чату, повідомлення)."""
        await self.chats()
        ent = await self._entity(chat_id) if chat_id else None
        out: list[tuple[int, str, Msg]] = []
        async for m in self._client.iter_messages(ent, search=query, limit=limit * 2):
            if since and m.date and m.date < since:
                break
            cid = chat_id or getattr(m, "chat_id", None) or 0
            info = self._dialogs.get(cid)
            if info:
                title = info[0].title
            else:
                chat = getattr(m, "chat", None)
                title = utils.get_display_name(chat) if chat else "?"
            out.append((cid, title, render(m)))
            if len(out) >= limit:
                break
        return out

    async def export_messages(self, chat_id: int, min_id: int, limit: int) -> list[Msg]:
        """Повідомлення чату з id > min_id, від старіших до новіших, з повним текстом.

        Для запису вибраного чату в SharePoint. Не позначає прочитаним.
        """
        ent = await self._entity(chat_id)
        msgs = []
        async for m in self._client.iter_messages(ent, min_id=min_id, reverse=True, limit=limit):
            if getattr(m, "action", None):
                continue  # службові: «X приєднався», «змінено назву» тощо
            msgs.append(render(m, 0))
        return msgs

    async def send(self, chat_id: int, text: str, reply_to: int | None = None) -> int:
        """Надсилає повідомлення від імені власника. Викликати ЛИШЕ після його кнопки «Надіслати»."""
        ent = await self._entity(chat_id)
        sent = await self._client.send_message(ent, text, reply_to=reply_to, parse_mode=None, link_preview=False)
        self._dialogs_at = 0.0  # список чатів змінився
        return sent.id
