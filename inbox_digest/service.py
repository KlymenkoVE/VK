"""Серце програми: розбір за розкладом, особистий бот, кнопки у зведенні."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from botapi import BotAPI, BotError
from classify import fallback_verdict
from digest import PREF_LABELS, build_digest, decide, digest_items, keyboard, prefs_keyboard
from settings import Settings
from store import Prefs, State

log = logging.getLogger("service")

CATCH_UP = timedelta(hours=4)  # якщо HA був вимкнений о 07:30 — розбір пізніше, але не пізніше ніж за 4 год
HELP = (
    "Я надсилаю ранковий розбір вашого Telegram.\n"
    "/run — розібрати зараз\n"
    "/status — коли був останній розбір"
)


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — неправильна назва зони в налаштуваннях
        return ZoneInfo("Europe/Kyiv")


def due(now: datetime, hhmm: str, last_date: str | None) -> bool:
    """Чи час запускати щоденний розбір (раз на день, з наздоганянням до CATCH_UP)."""
    h, m = (int(x) for x in hhmm.split(":"))
    target = datetime.combine(now.date(), time(h, m), tzinfo=now.tzinfo)
    if last_date == now.date().isoformat():
        return False
    return target <= now < target + CATCH_UP


def next_run(now: datetime, hhmm: str, last_date: str | None) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    day: date = now.date()
    target = datetime.combine(day, time(h, m), tzinfo=now.tzinfo)
    if last_date == day.isoformat() or now >= target + CATCH_UP:
        target = datetime.combine(day + timedelta(days=1), time(h, m), tzinfo=now.tzinfo)
    return target


class Service:
    def __init__(self, settings: Settings, data_dir: Path, reader, bot: BotAPI | None, classifier_factory, clock=None):
        self.settings = settings
        self.tz = _tz(settings.timezone)
        self.state = State(data_dir)
        self.prefs = Prefs(data_dir)
        self.reader = reader
        self.bot = bot
        self.make_classifier = classifier_factory
        self.now = clock or (lambda: datetime.now(self.tz))
        self.running = False
        self.last_error = ""
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> None:
        """Фонове завдання з утриманням посилання (інакше asyncio може його прибрати)."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- власник ---
    @property
    def owner_id(self) -> int | None:
        return self.state.data.get("owner_id")

    async def refresh_owner(self) -> None:
        if not self.reader or not await self.reader.is_authorized():
            return
        uid, name = await self.reader.me()
        if self.state.data.get("owner_id") != uid or self.state.data.get("owner_name") != name:
            self.state.data["owner_id"] = uid
            self.state.data["owner_name"] = name
            self.state.save()

    def forget_owner(self) -> None:
        for key in ("owner_id", "owner_name", "bot_started", "last_digest"):
            self.state.data.pop(key, None)
        self.state.save()

    # --- розбір ---
    async def run_digest(self, reason: str) -> str:
        if self._lock.locked():
            return "Розбір уже йде."
        async with self._lock:
            self.running = True
            try:
                return await self._run(reason)
            finally:
                self.running = False

    async def _run(self, reason: str) -> str:
        s = self.settings
        if not self.reader:
            return self._fail("Не заповнено telegram_api_id / telegram_api_hash.")
        if not await self.reader.is_authorized():
            return self._fail("Немає входу в Telegram — увійдіть на сторінці програми.")
        await self.refresh_owner()

        chats = await self.reader.collect(
            include_archived=s.include_archived, max_chats=s.max_chats, per_chat=s.messages_per_chat
        )
        classifier = self.make_classifier() if chats else None
        if chats and classifier:
            verdicts, problems = await classifier.classify(chats)
        else:
            verdicts = {c.chat_id: fallback_verdict(c) for c in chats}
            problems = ["немає ключа Claude API"] if chats else []

        decisions = [decide(c, verdicts[c.chat_id], self.prefs.get(c.chat_id), s) for c in chats]
        for d in decisions:
            if d.auto_read:
                try:
                    d.marked = await self.reader.mark_read(d.chat.chat_id, d.chat.max_id)
                except Exception as e:  # noqa: BLE001 — один чат не має зупиняти весь розбір
                    log.warning("Не вдалося позначити чат прочитаним: %s", type(e).__name__)

        now = self.now()
        digest_id = int(now.timestamp() // 60) % 100_000_000
        items = digest_items(decisions)
        self.state.data["last_digest"] = {"id": digest_id, "at": now.isoformat(), "items": items}

        sent = await self._send(build_digest(decisions, now, problems), keyboard(digest_id, items))
        usage = getattr(classifier, "usage", None)
        cost = usage.cost(s.model) if usage else None
        stats = {
            "at": now.isoformat(),
            "reason": reason,
            "chats": len(chats),
            "unread": sum(c.unread for c in chats),
            "read": sum(1 for d in decisions if d.verdict.category == "read"),
            "brief": sum(1 for d in decisions if d.verdict.category == "brief"),
            "noise": sum(1 for d in decisions if d.verdict.category == "noise"),
            "marked": sum(1 for d in decisions if d.marked),
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cost_usd": round(cost, 4) if cost is not None else None,
            "problems": problems,
            "sent": sent,
        }
        self.state.data["last_run"] = stats
        self.state.save()
        log.info("Розбір: %s чатів, позначено %s, надіслано %s", stats["chats"], stats["marked"], sent)
        if sent:
            self.last_error = ""
        return f"Готово: {stats['chats']} чатів, позначено прочитаними {stats['marked']}."

    def _fail(self, text: str) -> str:
        self.last_error = text
        log.warning(text)
        return text

    async def _send(self, texts: list[str], kb: dict | None) -> bool:
        if not self.bot:
            self.last_error = "Не заповнено bot_token — зведення нема куди надіслати."
            return False
        if not self.owner_id:
            self.last_error = "Невідомий власник — увійдіть у Telegram на сторінці програми."
            return False
        try:
            for i, text in enumerate(texts):
                await self.bot.send(self.owner_id, text, kb if i == len(texts) - 1 else None)
        except BotError as e:
            if e.code == 403:
                self.last_error = "Бот не може вам написати — відкрийте його в Telegram і натисніть «Старт»."
            elif e.code == 401:
                self.last_error = "Токен бота не підходить."
            else:
                self.last_error = f"Не вдалося надіслати зведення: {e}"
            log.warning(self.last_error)
            return False
        return True

    # --- розклад ---
    def next_run_at(self) -> datetime:
        return next_run(self.now(), self.settings.digest_time, self.state.data.get("last_scheduled"))

    async def scheduler_loop(self) -> None:
        while True:
            now = self.now()
            if due(now, self.settings.digest_time, self.state.data.get("last_scheduled")):
                self.state.data["last_scheduled"] = now.date().isoformat()
                self.state.save()
                try:
                    await self.run_digest("schedule")
                except Exception:  # noqa: BLE001
                    log.exception("Розбір за розкладом упав")
                    self.last_error = "Розбір за розкладом упав — див. журнал програми."
            await asyncio.sleep(30)

    # --- бот ---
    async def bot_loop(self) -> None:
        if not self.bot:
            return
        try:
            await self.bot.call("setMyCommands", {"commands": [
                {"command": "run", "description": "Розібрати зараз"},
                {"command": "status", "description": "Останній розбір"},
            ]})
        except BotError as e:
            log.warning("Не вдалося задати команди бота: %s", e)
        offset = self.state.data.get("bot_offset")
        while True:
            try:
                updates = await self.bot.updates(offset)
            except BotError as e:
                if e.code == 401:
                    self.last_error = "Токен бота не підходить."
                    await asyncio.sleep(600)
                elif e.code == 409:
                    # Хтось інший теж читає оновлення цього бота (вебхук чи друга копія).
                    self.last_error = "Цей бот уже використовує інша програма."
                    await asyncio.sleep(60)
                else:
                    await asyncio.sleep(10)
                continue
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    await self.handle_update(upd)
                except Exception:  # noqa: BLE001
                    log.exception("Помилка обробки оновлення бота")
            if updates:
                self.state.data["bot_offset"] = offset
                self.state.save()

    async def handle_update(self, upd: dict) -> None:
        if "callback_query" in upd:
            await self._on_callback(upd["callback_query"])
        elif "message" in upd:
            await self._on_message(upd["message"])

    async def _on_message(self, msg: dict) -> None:
        uid = (msg.get("from") or {}).get("id")
        if not self.owner_id or uid != self.owner_id:
            return  # чужим бот не відповідає взагалі
        text = (msg.get("text") or "").strip()
        if text.startswith("/start"):
            self.state.data["bot_started"] = True
            self.state.save()
            self.last_error = ""
            await self.bot.send(uid, "Привіт! Щоранку о " + self.settings.digest_time + " надсилатиму розбір.\n\n" + HELP)
        elif text.startswith("/run"):
            await self.bot.send(uid, "Розбираю… Зведення прийде за хвилину-дві.")
            self.spawn(self.run_digest("bot"))
        elif text.startswith("/status"):
            await self.bot.send(uid, self.status_text())
        else:
            await self.bot.send(uid, HELP)

    def status_text(self) -> str:
        last = self.state.data.get("last_run")
        nxt = self.next_run_at()
        lines = []
        if last:
            at = datetime.fromisoformat(last["at"]).astimezone(self.tz)
            lines.append(
                f"Останній розбір: {at:%d.%m %H:%M} — {last['chats']} чатів, "
                f"позначено прочитаними {last['marked']}."
            )
        else:
            lines.append("Розборів ще не було.")
        lines.append(f"Наступний: {nxt:%d.%m %H:%M}.")
        if self.last_error:
            lines.append("⚠️ " + self.last_error)
        return "\n".join(lines)

    async def _on_callback(self, cq: dict) -> None:
        uid = (cq.get("from") or {}).get("id")
        if not self.owner_id or uid != self.owner_id:
            await self.bot.answer(cq["id"], "Немає доступу")
            return
        parts = (cq.get("data") or "").split(":")
        digest = self.state.data.get("last_digest") or {}
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        try:
            did = int(parts[-1] if parts[0] != "p" else parts[1])
        except (ValueError, IndexError):
            await self.bot.answer(cq["id"])
            return
        if did != digest.get("id"):
            await self.bot.answer(cq["id"], "Це зведення вже застаріло — є новіше.")
            return
        items = digest.get("items", [])

        if parts[0] == "mr" and len(parts) == 3:
            cat = {"n": "noise", "b": "brief"}.get(parts[1])
            done = 0
            for item in items:
                if item["category"] == cat and not item["marked"]:
                    try:
                        if await self.reader.mark_read(item["chat_id"], item["max_id"]):
                            item["marked"] = True
                            done += 1
                    except Exception as e:  # noqa: BLE001
                        log.warning("Не вдалося позначити чат прочитаним: %s", type(e).__name__)
            self.state.save()
            await self.bot.answer(cq["id"], f"Позначено прочитаними: {done}")
            if chat_id and message_id:
                await self.bot.edit_markup(chat_id, message_id, keyboard(did, items))
        elif parts[0] == "cfg":
            await self.bot.answer(cq["id"])
            levels = {i["chat_id"]: self.prefs.get(i["chat_id"]) for i in items}
            await self.bot.send(
                uid,
                "Натискайте на чат, щоб змінити: звичайно → ⭐ завжди важливо → 🔇 завжди шум.\n"
                "Наступні розбори враховуватимуть ваш вибір.",
                prefs_keyboard(did, items, levels),
            )
        elif parts[0] == "p" and len(parts) == 3:
            idx = int(parts[2])
            if not 0 <= idx < len(items):
                await self.bot.answer(cq["id"])
                return
            item = items[idx]
            level = self.prefs.cycle(item["chat_id"], item["title"])
            await self.bot.answer(cq["id"], f"{item['title']}: {PREF_LABELS[level]}")
            levels = {i["chat_id"]: self.prefs.get(i["chat_id"]) for i in items}
            if chat_id and message_id:
                await self.bot.edit_markup(chat_id, message_id, prefs_keyboard(did, items, levels))
        else:
            await self.bot.answer(cq["id"])
