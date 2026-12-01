"""Серце програми: розбір за розкладом, особистий бот, кнопки у зведенні, агент."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from agent import PendingAction
from botapi import BotAPI, BotError
from classify import fallback_verdict
from digest import PREF_LABELS, build_digest, decide, digest_items, keyboard, prefs_keyboard
from model import KIND_NAMES
from settings import Settings
from store import Prefs, State

log = logging.getLogger("service")

CATCH_UP = timedelta(hours=4)  # якщо HA був вимкнений о 07:30 — розбір пізніше, але не пізніше ніж за 4 год
ACTION_TTL = timedelta(hours=24)  # скільки живе картка чернетки
HELP = (
    "Щоранку о {time} я надсилаю розбір непрочитаного в Telegram.\n\n"
    "А ще мені можна писати звичайними словами, наприклад:\n"
    "— що писав Петро про оплату?\n"
    "— підсумуй групу будинку за тиждень\n"
    "— відповідай Олені, що буду о 18:00\n"
    "Відповідь від вашого імені я лише готую: надсилаєте ви кнопкою «Надіслати».\n\n"
    "/run — розібрати зараз\n"
    "/status — останній розбір і витрати\n"
    "/new — почати розмову заново"
)


def split_text(text: str, limit: int = 4000) -> list[str]:
    """Ділить довгу відповідь на повідомлення Telegram (до 4096 символів), по рядках."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur or not chunks:
        chunks.append(cur)
    return chunks


def action_card(a: PendingAction) -> str:
    who = f"<b>{escape(a.title)}</b>"
    if a.username:
        who += f" (@{escape(a.username)})"
    who += f" — {KIND_NAMES.get(a.chat_kind, a.chat_kind)}"
    if a.kind == "send":
        reply = f"\nУ відповідь на повідомлення #{a.reply_to}" if a.reply_to else ""
        return f"✉️ <b>Чернетка від вашого імені</b>\nКому: {who}{reply}\n\n{escape(a.text)}"
    return f"👁 <b>Позначити прочитаним?</b>\n{who}"


def action_keyboard(a: PendingAction) -> dict:
    yes = "📤 Надіслати" if a.kind == "send" else "✅ Позначити"
    return {"inline_keyboard": [[
        {"text": yes, "callback_data": f"ac:s:{a.id}"},
        {"text": "✖️ Скасувати", "callback_data": f"ac:x:{a.id}"},
    ]]}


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
    def __init__(self, settings: Settings, data_dir: Path, reader, bot: BotAPI | None, classifier_factory,
                 clock=None, agent_factory=None, chatlog=None):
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
        self.make_agent = agent_factory
        self._agent = None
        self.agent_busy = False
        self.actions: dict[str, PendingAction] = {}
        self.chatlog = chatlog  # необов'язковий запис вибраного чату в SharePoint (chatlog.ChatLog)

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

    async def chatlog_loop(self) -> None:
        """Щогодини дописує вибраний чат у SharePoint (якщо цю функцію ввімкнено)."""
        if not self.chatlog:
            return
        await asyncio.sleep(60)  # даємо програмі спокійно запуститися
        while True:
            if self.chatlog.due(self.now()):
                await self.chatlog.run()
            await asyncio.sleep(60)

    async def _export_now(self, uid: int) -> None:
        text = await self.chatlog.run()
        await self.bot.send(uid, text, html=False)

    # --- бот ---
    async def bot_loop(self) -> None:
        if not self.bot:
            return
        try:
            commands = [
                {"command": "run", "description": "Розібрати зараз"},
                {"command": "status", "description": "Останній розбір і витрати"},
                {"command": "new", "description": "Почати розмову заново"},
            ]
            if self.chatlog:
                commands.append({"command": "export", "description": "Записати вибраний чат у SharePoint"})
            await self.bot.call("setMyCommands", {"commands": commands})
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
        help_text = HELP.format(time=self.settings.digest_time)
        if self.chatlog:
            help_text += "\n/export — дописати вибраний чат у SharePoint зараз"
        if text.startswith("/start"):
            self.state.data["bot_started"] = True
            self.state.save()
            self.last_error = ""
            await self.bot.send(uid, "Привіт! " + help_text, html=False)
        elif text.startswith("/run"):
            await self.bot.send(uid, "Розбираю… Зведення прийде за хвилину-дві.")
            self.spawn(self.run_digest("bot"))
        elif text.startswith("/status"):
            await self.bot.send(uid, self.status_text(), html=False)
        elif text.startswith("/export") and self.chatlog:
            if self.chatlog.running:
                await self.bot.send(uid, "Запис чату вже йде.")
            else:
                await self.bot.send(uid, "Записую чат у SharePoint…")
                self.spawn(self._export_now(uid))
        elif text.startswith("/new"):
            if self._agent:
                self._agent.reset()
            await self.bot.send(uid, "Добре, почнімо розмову спочатку.")
        elif not text or text.startswith("/"):
            await self.bot.send(uid, help_text, html=False)
        elif self.agent_busy:
            await self.bot.send(uid, "Ще працюю над попереднім запитанням — зачекайте трохи.")
        else:
            self.agent_busy = True
            self.spawn(self.ask_agent(uid, text))

    # --- агент ---
    def agent(self):
        if self._agent is None and self.make_agent:
            self._agent = self.make_agent(self.tz)
        return self._agent

    def agent_day(self) -> dict:
        today = self.now().date().isoformat()
        day = self.state.data.get("agent_day") or {}
        if day.get("date") != today:
            day = {"date": today, "usd": 0.0, "questions": 0}
        return day

    def agent_budget_left(self) -> float:
        return max(0.0, self.settings.agent_daily_limit_usd - self.agent_day()["usd"])

    async def _typing(self, uid: int) -> None:
        while True:
            try:
                await self.bot.typing(uid)
            except BotError:
                pass
            await asyncio.sleep(4)

    async def ask_agent(self, uid: int, question: str) -> None:
        """Запитання власника → агент → відповідь і картки дій. Виконується у фоні."""
        try:
            agent = self.agent()
            if self.settings.agent_daily_limit_usd <= 0:
                await self.bot.send(uid, "Помічника вимкнено: денний ліміт у налаштуваннях програми — 0.")
                return
            if not agent or not self.reader:
                await self.bot.send(uid, "Щоб я відповідав на запитання, потрібні ключ Claude API, "
                                         "api_id і api_hash у налаштуваннях програми.")
                return
            if not await self.reader.is_authorized():
                await self.bot.send(uid, "Немає входу в Telegram — увійдіть на сторінці програми в Home Assistant.")
                return
            typing = asyncio.create_task(self._typing(uid))
            try:
                reply = await agent.ask(question, self.now(), self.agent_budget_left())
            except Exception:  # noqa: BLE001
                log.exception("Агент упав")
                agent.reset()
                await self.bot.send(uid, "Щось пішло не так — розмову почато заново. Деталі в журналі програми.")
                return
            finally:
                typing.cancel()

            day = self.agent_day()
            day["usd"] = round(day["usd"] + (reply.cost or 0.0), 4)
            day["questions"] += 1
            self.state.data["agent_day"] = day
            self.state.save()

            text = reply.text
            if reply.cost is not None:
                text += f"\n\n≈ ${reply.cost:.2f}"
            for chunk in split_text(text):
                await self.bot.send(uid, chunk, html=False)
            now = self.now()
            for aid, act in list(self.actions.items()):
                if act.created and now - act.created > ACTION_TTL:
                    self.actions.pop(aid, None)
            for act in reply.actions:
                self.actions[act.id] = act
                await self.bot.send(uid, action_card(act), action_keyboard(act))
        except BotError as e:
            log.warning("Бот не зміг відповісти: %s", e)
        finally:
            self.agent_busy = False

    async def _on_action(self, cq: dict, parts: list[str]) -> None:
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        message_id = msg.get("message_id")
        if len(parts) != 3 or parts[1] not in ("s", "x"):
            await self.bot.answer(cq["id"])
            return
        act = self.actions.pop(parts[2], None)  # одразу забираємо — повторне натискання нічого не зробить
        if not act or (act.created and self.now() - act.created > ACTION_TTL):
            await self.bot.answer(cq["id"], "Ця картка вже недійсна.")
            if chat_id and message_id:
                await self.bot.edit_markup(chat_id, message_id, None)
            return
        agent = self._agent
        if parts[1] == "x":
            await self.bot.answer(cq["id"], "Скасовано")
            if chat_id and message_id:
                await self.bot.edit_text(chat_id, message_id, action_card(act) + "\n\n✖️ Скасовано")
            if agent:
                agent.note(f"власник скасував {'чернетку для' if act.kind == 'send' else 'позначку прочитаним для'} «{act.title}»")
            return
        try:
            if act.kind == "send":
                await self.reader.send(act.chat_id, act.text, act.reply_to)
                done = f"✅ Надіслано о {self.now():%H:%M}"
                event = f"власник надіслав чернетку в «{act.title}»"
            else:
                await self.reader.mark_read(act.chat_id, act.max_id)
                done = "✅ Позначено прочитаним"
                event = f"власник позначив «{act.title}» прочитаним"
        except Exception as e:  # noqa: BLE001
            self.actions[act.id] = act  # можна натиснути ще раз
            log.warning("Дія з картки не вдалася: %s", type(e).__name__)
            await self.bot.answer(cq["id"], f"Не вдалося: {type(e).__name__}. Спробуйте ще раз.")
            return
        log.info("Дія з картки: %s", "надіслано" if act.kind == "send" else "позначено прочитаним")
        await self.bot.answer(cq["id"], done)
        if chat_id and message_id:
            await self.bot.edit_text(chat_id, message_id, action_card(act) + "\n\n" + done)
        if agent:
            agent.note(event)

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
        day = self.agent_day()
        lines.append(f"Помічник сьогодні: {day['questions']} запитань, ≈ ${day['usd']:.2f} "
                     f"з ліміту ${self.settings.agent_daily_limit_usd:.2f}.")
        if self.chatlog:
            lines.append(self.chatlog.status_line())
        if self.last_error:
            lines.append("⚠️ " + self.last_error)
        return "\n".join(lines)

    async def _on_callback(self, cq: dict) -> None:
        uid = (cq.get("from") or {}).get("id")
        if not self.owner_id or uid != self.owner_id:
            await self.bot.answer(cq["id"], "Немає доступу")
            return
        parts = (cq.get("data") or "").split(":")
        if parts[0] == "ac":
            await self._on_action(cq, parts)
            return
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
