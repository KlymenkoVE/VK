"""Прості структури даних, спільні для всіх модулів."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

CATEGORIES = ("read", "brief", "noise")
KIND_NAMES = {"private": "особистий", "bot": "бот", "group": "група", "channel": "канал"}


@dataclass
class Msg:
    id: int
    date: datetime
    sender: str
    text: str
    mentions_me: bool = False


@dataclass
class ChatUnread:
    chat_id: int  # peer id у форматі Telethon (канали й супергрупи — від'ємні, -100…)
    title: str
    kind: str  # private | bot | group | channel
    unread: int
    mentions: int
    muted: bool
    max_id: int  # найновіше повідомлення на момент розбору — до нього й позначаємо «прочитано»
    username: str | None = None
    channel_id: int | None = None  # внутрішній id каналу/супергрупи для посилань t.me/c/…
    messages: list[Msg] = field(default_factory=list)
    marked_unread: bool = False


@dataclass
class Verdict:
    category: str  # read | brief | noise
    summary: str = ""
    action: str = ""
    urgent: bool = False
    source: str = "model"  # model | fallback | pref


@dataclass
class Decision:
    chat: ChatUnread
    verdict: Verdict
    auto_read: bool = False
    marked: bool = False
