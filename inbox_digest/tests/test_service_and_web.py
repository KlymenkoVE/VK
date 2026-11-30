import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from conftest import FakeBot, FakeReader, make_chat
from model import Verdict
from service import Service
from tg_reader import LoginError
import web as web_mod
from web import make_app

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=ZoneInfo("Europe/Kyiv"))


class FakeClassifier:
    def __init__(self, cats):
        self.cats = cats
        self.usage = None

    async def classify(self, chats):
        return {c.chat_id: Verdict(self.cats[c.chat_id], "підсумок") for c in chats}, []


def make_service(tmp_path, settings, chats, cats, bot=None):
    reader = FakeReader(chats)
    svc = Service(settings, tmp_path, reader, bot or FakeBot(), lambda: FakeClassifier(cats), clock=lambda: NOW)
    return svc, reader


async def test_run_marks_only_allowed_and_sends_to_owner(tmp_path, settings):
    chats = [make_chat(1, "private"), make_chat(-100, "channel", channel_id=100), make_chat(-200, "group")]
    cats = {1: "noise", -100: "noise", -200: "read"}
    svc, reader = make_service(tmp_path, settings, chats, cats)
    await svc.run_digest("test")
    assert reader.marked == [(-100, 100)]  # особистий шум не чіпаємо
    owner, text, kb = svc.bot.sent[-1]
    assert owner == 42 and "Ранковий розбір" in text
    assert kb["inline_keyboard"][0][0]["callback_data"].startswith("mr:n:")
    state = json.loads((tmp_path / "state.json").read_text())
    assert "привіт" not in json.dumps(state, ensure_ascii=False)  # тексти повідомлень не зберігаються
    assert state["last_run"]["marked"] == 1 and state["last_run"]["sent"]


async def test_not_authorized_reports(tmp_path, settings):
    svc, reader = make_service(tmp_path, settings, [], {})
    reader.authorized = False
    msg = await svc.run_digest("test")
    assert "Немає входу" in msg and svc.last_error


async def test_bot_forbidden_explains(tmp_path, settings):
    svc, _ = make_service(tmp_path, settings, [make_chat(1)], {1: "read"}, bot=FakeBot(fail_code=403))
    await svc.run_digest("test")
    assert "Старт" in svc.last_error


async def callback(svc, data, uid=42):
    await svc.handle_update({"callback_query": {
        "id": "q", "from": {"id": uid}, "data": data, "message": {"chat": {"id": 42}, "message_id": 5},
    }})


async def test_button_marks_remaining_noise(tmp_path, settings):
    chats = [make_chat(1, "private"), make_chat(-100, "channel", channel_id=100)]
    svc, reader = make_service(tmp_path, settings, chats, {1: "noise", -100: "noise"})
    await svc.run_digest("test")
    did = svc.state.data["last_digest"]["id"]
    await callback(svc, f"mr:n:{did}")
    assert (1, 100) in reader.marked
    assert svc.bot.answers[-1] == "Позначено прочитаними: 1"
    await callback(svc, f"mr:n:{did - 1}")
    assert "застаріло" in svc.bot.answers[-1]


async def test_strangers_are_ignored(tmp_path, settings):
    svc, reader = make_service(tmp_path, settings, [make_chat(1, "private")], {1: "noise"})
    await svc.run_digest("test")
    did = svc.state.data["last_digest"]["id"]
    sent_before = len(svc.bot.sent)
    await callback(svc, f"mr:n:{did}", uid=999)
    await svc.handle_update({"message": {"from": {"id": 999}, "text": "/run"}})
    assert reader.marked == [] and len(svc.bot.sent) == sent_before
    assert svc.bot.answers[-1] == "Немає доступу"


async def test_pref_cycle_via_button(tmp_path, settings):
    svc, _ = make_service(tmp_path, settings, [make_chat(-200, "group", title="Група")], {-200: "brief"})
    await svc.run_digest("test")
    did = svc.state.data["last_digest"]["id"]
    await callback(svc, f"p:{did}:0")
    assert svc.prefs.get(-200) == "important"
    await callback(svc, f"p:{did}:0")
    assert svc.prefs.get(-200) == "noise"
    await callback(svc, f"p:{did}:7")  # неіснуючий рядок — без помилки


async def test_start_command(tmp_path, settings):
    svc, _ = make_service(tmp_path, settings, [], {})
    await svc.refresh_owner()
    await svc.handle_update({"message": {"from": {"id": 42}, "text": "/start"}})
    assert svc.state.data["bot_started"] and "07:30" in svc.bot.sent[-1][1]


# --- сторінка в HA ---
class LoginReader(FakeReader):
    def __init__(self):
        super().__init__([], authorized=False)
        self.phone = None

    async def send_code(self, phone):
        self.phone = phone
        self.waiting_for = "code"

    async def sign_in_code(self, code):
        if code != "12345":
            raise LoginError("Код не підходить. Спробуйте ще раз.")
        self.waiting_for = "password"
        return False

    async def sign_in_password(self, pw):
        self.authorized = True


@pytest.fixture
async def page_client(aiohttp_client, tmp_path, settings):
    reader = LoginReader()
    svc = Service(settings, tmp_path, reader, FakeBot(), lambda: None, clock=lambda: NOW)
    app = make_app(svc, allowed={"127.0.0.1"})
    client = await aiohttp_client(app)
    return client, app, reader, svc


async def test_page_blocks_other_addresses(aiohttp_client, tmp_path, settings):
    svc = Service(settings, tmp_path, None, None, lambda: None, clock=lambda: NOW)
    client = await aiohttp_client(make_app(svc))  # дозволено лише 172.30.32.2
    r = await client.get("/")
    assert r.status == 403


async def test_login_flow_and_csrf(page_client):
    client, app, reader, svc = page_client
    r = await client.get("/")
    assert "номер телефону" in await r.text()
    r = await client.post("/login/phone", data={"phone": "+380 67 000"})
    assert r.status == 403  # без csrf
    csrf = app[web_mod.PAGE].csrf
    r = await client.post("/login/phone", data={"phone": "+380670000000", "csrf": csrf}, allow_redirects=False)
    assert r.status == 303 and reader.phone == "+380670000000"
    r = await client.post("/login/code", data={"code": "1", "csrf": csrf})
    assert "Код не підходить" in await r.text()
    await client.post("/login/code", data={"code": "12345", "csrf": csrf})
    r = await client.post("/login/password", data={"password": "pw", "csrf": csrf})
    text = await r.text()
    assert "Увійшли як" in text and "Власник" in text
    assert svc.owner_id == 42
