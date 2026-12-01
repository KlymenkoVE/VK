import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from model import ChatInfo, ChatUnread, Msg  # noqa: E402
from settings import Settings  # noqa: E402


def make_chat(chat_id=1, kind="private", title="Іван", unread=2, mentions=0, muted=False, texts=("привіт",), **kw):
    msgs = [
        Msg(id=100 + i, date=datetime(2026, 12, 1, 7, i, tzinfo=timezone.utc), sender="Іван", text=t)
        for i, t in enumerate(texts)
    ]
    return ChatUnread(
        chat_id=chat_id, title=title, kind=kind, unread=unread, mentions=mentions, muted=muted,
        max_id=msgs[-1].id if msgs else 0, messages=msgs, **kw,
    )


@pytest.fixture
def settings():
    return Settings(telegram_api_id=1, telegram_api_hash="h", bot_token="t", anthropic_api_key="k")


class FakeReader:
    def __init__(self, chats=(), authorized=True, infos=(), history=None, found=()):
        self.unread_chats = list(chats)
        self.authorized = authorized
        self.marked = []
        self.sent = []
        self.waiting_for = "phone"
        self.infos = {i.chat_id: i for i in infos}
        self.history_msgs = history or {}
        self.found = list(found)
        self.calls = []

    async def is_authorized(self):
        return self.authorized

    async def me(self):
        return 42, "Власник"

    async def collect(self, **kw):
        return self.unread_chats

    async def mark_read(self, chat_id, max_id):
        self.marked.append((chat_id, max_id))
        return True

    async def chats(self, refresh=False):
        return list(self.infos.values())

    async def chat(self, chat_id, refresh=False):
        return self.infos.get(chat_id)

    async def history(self, chat_id, limit=30, before=None, after=None):
        self.calls.append(("history", chat_id, limit, before, after))
        return self.history_msgs.get(chat_id, [])[-limit:]

    async def search(self, query, chat_id=None, limit=20, since=None):
        self.calls.append(("search", query, chat_id, limit, since))
        return self.found[:limit]

    async def send(self, chat_id, text, reply_to=None):
        self.sent.append((chat_id, text, reply_to))
        return 999


def make_info(chat_id=1, title="Олена", kind="private", **kw):
    return ChatInfo(chat_id=chat_id, title=title, kind=kind, **kw)


def make_msg(id=1, text="привіт", sender="Олена", out=False, minute=0):
    return Msg(id=id, date=datetime(2026, 12, 1, 7, minute, tzinfo=timezone.utc), sender=sender, text=text, out=out)


class FakeBot:
    def __init__(self, fail_code=None):
        self.sent = []
        self.answers = []
        self.markups = []
        self.edits = []
        self.fail_code = fail_code

    async def send(self, chat_id, text, keyboard=None, html=True):
        if self.fail_code:
            from botapi import BotError
            raise BotError("sendMessage", "Forbidden", self.fail_code)
        self.sent.append((chat_id, text, keyboard))
        return len(self.sent)

    async def edit_text(self, chat_id, message_id, text, keyboard=None):
        self.edits.append(text)

    async def typing(self, chat_id):
        return None

    async def answer(self, cid, text=""):
        self.answers.append(text)

    async def edit_markup(self, chat_id, message_id, keyboard):
        self.markups.append(keyboard)

    async def call(self, method, params=None, http_timeout=30):
        return True
