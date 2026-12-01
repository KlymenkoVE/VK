"""Запис одного вибраного чату в теку SharePoint (необов'язкова функція).

Щогодини програма дописує нові повідомлення чату у файли по днях:
<тека>/<РРРР-ММ>/<РРРР-ММ-ДД>.md (дата — за часовим поясом програми).
Перший запуск записує всю історію чату, порціями по BATCH повідомлень, доки не дожене.

На диску Home Assistant тексти не зберігаються: лише id чату, id останнього записаного
повідомлення й лічильники. Редагування й видалення після запису не відстежуються.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta

from model import ChatInfo, Msg
from sharepoint import SharePointError, clean_folder

log = logging.getLogger("chatlog")

BATCH = 2000  # повідомлень за один запуск — щоб перша історія не тримала Telegram надовго
INTERVAL = timedelta(hours=1)
CATCH_UP_PAUSE = timedelta(minutes=2)  # пауза між порціями, поки записується стара історія
_ID_RE = re.compile(r"^\*\*\d\d:\d\d · .*?\*\* · \[?#(\d+)", re.M)


class ChatLogError(Exception):
    """Помилка з поясненням українською."""


def find_chat(chats: list[ChatInfo], wanted: str) -> ChatInfo:
    """Чат за числовим id, @ім'ям або точною назвою (без різниці великих і малих літер)."""
    w = wanted.strip()
    if re.fullmatch(r"-?\d+", w):
        found = [c for c in chats if c.chat_id == int(w)]
    elif w.startswith("@"):
        found = [c for c in chats if (c.username or "").casefold() == w[1:].casefold()]
    else:
        found = [c for c in chats if c.title.strip().casefold() == w.casefold()]
    if not found:
        raise ChatLogError(f"Чат «{w}» не знайдено серед ваших чатів. Перевірте export_chat.")
    if len(found) > 1:
        ids = ", ".join(str(c.chat_id) for c in found)
        raise ChatLogError(f"Чатів з назвою «{w}» кілька ({ids}) — вкажіть в export_chat потрібний id.")
    return found[0]


def msg_link(chat: ChatInfo, msg_id: int) -> str | None:
    if chat.username:
        return f"https://t.me/{chat.username}/{msg_id}"
    if chat.channel_id:
        return f"https://t.me/c/{chat.channel_id}/{msg_id}"
    return None


def file_header(chat: ChatInfo, day: date, tz_name: str) -> str:
    return (
        f"# {chat.title}: {day:%d.%m.%Y}\n\n"
        f"Запис чату Telegram (програма «Ранковий розбір»). Час — {tz_name}. "
        "Нові повідомлення дописуються щогодини; редагування й видалення після запису не відстежуються.\n\n"
    )


def format_message(m: Msg, chat: ChatInfo, tz, me_name: str) -> str:
    local = m.date.astimezone(tz)
    who = me_name if m.out else (m.sender or "?")
    link = msg_link(chat, m.id)
    ref = f"[#{m.id}]({link})" if link else f"#{m.id}"
    head = f"**{local:%H:%M} · {who}** · {ref}"
    if m.reply_to:
        head += f" · ↩ #{m.reply_to}"
    body = (m.text or "[порожнє повідомлення]").replace("\r\n", "\n")
    quoted = "\n".join("> " + line if line else ">" for line in body.split("\n"))
    return f"{head}\n{quoted}\n\n"


def existing_ids(text: str) -> set[int]:
    return {int(x) for x in _ID_RE.findall(text)}


def by_day(msgs: list[Msg], tz) -> dict[date, list[Msg]]:
    out: dict[date, list[Msg]] = {}
    for m in msgs:
        out.setdefault(m.date.astimezone(tz).date(), []).append(m)
    return out


class ChatLog:
    def __init__(self, settings, reader, sharepoint, state, tz, clock=None):
        self.settings = settings
        self.reader = reader
        self.sp = sharepoint
        self.state = state
        self.tz = tz
        self.now = clock or (lambda: datetime.now(tz))
        self._lock = asyncio.Lock()

    @property
    def info(self) -> dict:
        return self.state.data.get("chatlog") or {}

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def due(self, now: datetime) -> bool:
        info = self.info
        last = info.get("last_run_at")
        if not last:
            return True
        passed = now - datetime.fromisoformat(last)
        return passed >= (CATCH_UP_PAUSE if info.get("more") and not info.get("error") else INTERVAL)

    async def run(self) -> str:
        if self._lock.locked():
            return "Запис чату вже йде."
        async with self._lock:
            info = dict(self.info)
            try:
                text = await self._run(info)
                info["error"] = ""
            except (ChatLogError, SharePointError) as e:
                text = str(e)
                info = dict(self.info) | {"error": text}
            except Exception as e:  # noqa: BLE001 — помилка має потрапити на сторінку, а не зупинити програму
                log.exception("Запис чату впав")
                text = f"Запис чату впав: {type(e).__name__} — див. журнал програми."
                info = dict(self.info) | {"error": text}
            info["last_run_at"] = self.now().isoformat()
            self.state.data["chatlog"] = info
            self.state.save()
            log.info("Запис чату: %s", text)
            return text

    async def _run(self, info: dict) -> str:
        s = self.settings
        missing = s.export_missing()
        if missing:
            raise ChatLogError("Для запису чату не заповнено: " + ", ".join(missing))
        if not self.reader or not await self.reader.is_authorized():
            raise ChatLogError("Немає входу в Telegram — увійдіть на сторінці програми.")
        chat = find_chat(await self.reader.chats(refresh=True), s.export_chat)
        if info.get("chat_id") != chat.chat_id:
            info.clear()
            info.update({"chat_id": chat.chat_id, "last_id": 0, "total": 0})
        info["title"] = chat.title
        msgs = await self.reader.export_messages(chat.chat_id, info.get("last_id", 0), BATCH)
        me = self.state.data.get("owner_name") or "Я"
        folder = clean_folder(s.sharepoint_folder)
        written = 0
        for day, items in by_day(msgs, self.tz).items():
            path = f"{folder}/{day:%Y-%m}/{day:%Y-%m-%d}.md"
            old = await self.sp.download(path)
            text = old.decode("utf-8") if old else file_header(chat, day, getattr(self.tz, "key", str(self.tz)))
            seen = existing_ids(text)
            new = [m for m in items if m.id not in seen]
            if new:
                text += "".join(format_message(m, chat, self.tz, me) for m in new)
                await self.sp.upload(path, text.encode("utf-8"))
            written += len(new)
            info["last_id"] = items[-1].id
            info["total"] = info.get("total", 0) + len(new)
            info["last_file"] = path
            # зберігаємо після кожного дня: перерваний запуск продовжить з того ж місця
            self.state.data["chatlog"] = info | {"more": True}
            self.state.save()
        info["more"] = len(msgs) >= BATCH
        tail = " Стару історію дописую далі." if info["more"] else ""
        return f"«{chat.title}»: записано {written} нових повідомлень.{tail}"

    def status_line(self) -> str:
        info = self.info
        if not info.get("last_run_at"):
            return "Запис чату в SharePoint: ще не запускався."
        at = datetime.fromisoformat(info["last_run_at"]).astimezone(self.tz)
        line = (f"Запис чату «{info.get('title', '?')}» у SharePoint: {at:%d.%m %H:%M}, "
                f"усього записано {info.get('total', 0)} повідомлень.")
        if info.get("more"):
            line += " Стара історія ще дописується."
        if info.get("error"):
            line += " ⚠️ " + info["error"]
        return line
