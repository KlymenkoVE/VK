"""Правила «що позначати прочитаним» і текст ранкового зведення."""
from __future__ import annotations

from datetime import datetime
from html import escape

from model import ChatUnread, Decision, Verdict
from settings import Settings

MESSAGE_LIMIT = 3800  # Telegram дозволяє 4096 знаків; лишаємо запас на розмітку
MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня",
          "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")


def decide(chat: ChatUnread, verdict: Verdict, pref: str, settings: Settings) -> Decision:
    """Остаточна категорія і чи позначати прочитаним без питання.

    - Налаштування власника важливіше за оцінку Claude.
    - Чат, де власника згадали, ніколи не буває «шумом».
    - Особисті чати автоматично не позначаються ніколи: людина побачила б ✓✓.
    - Якщо Claude був недоступний (прості правила) — нічого не позначаємо.
    """
    v = Verdict(verdict.category, verdict.summary, verdict.action, verdict.urgent, verdict.source)
    if pref == "important" and v.category != "read":
        v.category, v.source = "read", "pref"
    elif pref == "noise" and v.category != "noise":
        v.category, v.source, v.urgent = "noise", "pref", False
    if chat.mentions and v.category == "noise":
        v.category = "brief"
    allowed = {
        "group": settings.auto_read_groups,
        "channel": settings.auto_read_channels,
        "bot": settings.auto_read_bots,
        "private": False,
    }.get(chat.kind, False)
    auto = v.category == "noise" and v.source != "fallback" and allowed and not chat.mentions
    return Decision(chat=chat, verdict=v, auto_read=auto)


def chat_link(chat: ChatUnread) -> str | None:
    if chat.username:
        if chat.kind in ("group", "channel") and chat.max_id:
            return f"https://t.me/{chat.username}/{chat.max_id}"
        return f"https://t.me/{chat.username}"
    if chat.channel_id and chat.max_id:
        return f"https://t.me/c/{chat.channel_id}/{chat.max_id}"
    if chat.kind in ("private", "bot") and chat.chat_id > 0:
        return f"tg://user?id={chat.chat_id}"
    return None


def _title(chat: ChatUnread) -> str:
    name = escape(chat.title)
    link = chat_link(chat)
    return f'<a href="{escape(link)}">{name}</a>' if link else f"<b>{name}</b>"


def _when(now: datetime) -> str:
    return f"{now.day} {MONTHS[now.month - 1]}, {now:%H:%M}"


def _pack(lines: list[str]) -> list[str]:
    out, cur = [], ""
    for line in lines:
        piece = line if not cur else "\n" + line
        if cur and len(cur) + len(piece) > MESSAGE_LIMIT:
            out.append(cur)
            cur = line
        else:
            cur += piece
    if cur:
        out.append(cur)
    return out


def build_digest(decisions: list[Decision], now: datetime, problems: list[str]) -> list[str]:
    if not decisions:
        return [f"☀️ <b>Ранковий розбір</b> · {_when(now)}\nНепрочитаних немає 🎉"]

    total = sum(d.chat.unread for d in decisions)
    lines = [
        f"☀️ <b>Ранковий розбір</b> · {_when(now)}",
        f"Непрочитаних: {total} у {len(decisions)} чатах.",
    ]
    if problems:
        lines.append("⚠️ " + escape("; ".join(problems)) + ". Ці чати розкладено за простими правилами й не позначено прочитаними.")

    read = [d for d in decisions if d.verdict.category == "read"]
    read.sort(key=lambda d: (not d.verdict.urgent, d.chat.kind != "private"))
    brief = [d for d in decisions if d.verdict.category == "brief"]
    noise = [d for d in decisions if d.verdict.category == "noise"]

    if read:
        lines += ["", f"🔴 <b>Прочитати самому</b> ({len(read)})"]
        for i, d in enumerate(read, 1):
            flag = "❗ " if d.verdict.urgent else ""
            text = escape(d.verdict.summary) or "—"
            action = f" → <i>{escape(d.verdict.action)}</i>" if d.verdict.action else ""
            lines.append(f"{i}. {flag}{_title(d.chat)} ({d.chat.unread}): {text}{action}")

    if brief:
        lines += ["", f"🟡 <b>Коротко</b> ({len(brief)})"]
        for d in brief:
            lines.append(f"• {_title(d.chat)} ({d.chat.unread}): {escape(d.verdict.summary) or '—'}")

    if noise:
        lines += ["", f"⚪ <b>Шум</b> ({len(noise)})"]
        done = [d for d in noise if d.marked]
        left = [d for d in noise if not d.marked]
        if done:
            names = ", ".join(f"{escape(d.chat.title)} ({d.chat.unread})" for d in done)
            lines.append(f"Позначив прочитаними: {names}")
        if left:
            names = ", ".join(f"{escape(d.chat.title)} ({d.chat.unread})" for d in left)
            lines.append(f"Не чіпав (особисті чи без дозволу): {names}")
    return _pack(lines)


def digest_items(decisions: list[Decision]) -> list[dict]:
    """Що зберігаємо про зведення для кнопок: без текстів повідомлень."""
    return [
        {
            "chat_id": d.chat.chat_id,
            "title": d.chat.title,
            "kind": d.chat.kind,
            "category": d.verdict.category,
            "max_id": d.chat.max_id,
            "marked": d.marked,
        }
        for d in decisions
    ]


def keyboard(digest_id: int, items: list[dict]) -> dict | None:
    rows = []
    n_noise = sum(1 for i in items if i["category"] == "noise" and not i["marked"])
    n_brief = sum(1 for i in items if i["category"] == "brief" and not i["marked"])
    if n_noise:
        rows.append([{"text": f"✅ Прочитано: решта шуму ({n_noise})", "callback_data": f"mr:n:{digest_id}"}])
    if n_brief:
        rows.append([{"text": f"✅ Прочитано: «Коротко» ({n_brief})", "callback_data": f"mr:b:{digest_id}"}])
    if items:
        rows.append([{"text": "⚙️ Важливість чатів", "callback_data": f"cfg:{digest_id}"}])
    return {"inline_keyboard": rows} if rows else None


PREF_LABELS = {"": "звичайно", "important": "⭐ завжди важливо", "noise": "🔇 завжди шум"}


def prefs_keyboard(digest_id: int, items: list[dict], levels: dict[int, str], limit: int = 40) -> dict:
    rows = []
    for idx, item in enumerate(items[:limit]):
        title = item["title"] if len(item["title"]) <= 28 else item["title"][:27] + "…"
        label = PREF_LABELS.get(levels.get(item["chat_id"], ""), "звичайно")
        rows.append([{"text": f"{title} · {label}", "callback_data": f"p:{digest_id}:{idx}"}])
    return {"inline_keyboard": rows}
