import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from model import ChatUnread, Msg  # noqa: E402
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
    def __init__(self, chats, authorized=True):
        self.chats = chats
        self.authorized = authorized
        self.marked = []
        self.waiting_for = "phone"

    async def is_authorized(self):
        return self.authorized

    async def me(self):
        return 42, "Власник"

    async def collect(self, **kw):
        return self.chats

    async def mark_read(self, chat_id, max_id):
        self.marked.append((chat_id, max_id))
        return True


class FakeBot:
    def __init__(self, fail_code=None):
        self.sent = []
        self.answers = []
        self.markups = []
        self.fail_code = fail_code

    async def send(self, chat_id, text, keyboard=None):
        if self.fail_code:
            from botapi import BotError
            raise BotError("sendMessage", "Forbidden", self.fail_code)
        self.sent.append((chat_id, text, keyboard))
        return len(self.sent)

    async def answer(self, cid, text=""):
        self.answers.append(text)

    async def edit_markup(self, chat_id, message_id, keyboard):
        self.markups.append(keyboard)

    async def call(self, method, params=None, http_timeout=30):
        return True
