import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

import chatlog as cl
import sharepoint as spmod
from chatlog import ChatLog, ChatLogError, existing_ids, find_chat, format_message
from conftest import FakeReader, make_info
from model import Msg
from service import Service
from settings import Settings, from_dict
from sharepoint import SharePoint, SharePointError, clean_folder, site_ref
from store import State

KYIV = ZoneInfo("Europe/Kyiv")
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=KYIV)

EXPORT = dict(
    telegram_api_id=1, telegram_api_hash="h", bot_token="t", anthropic_api_key="k",
    export_chat="Група проєкту", ms_tenant_id="tenant", ms_client_id="client", ms_client_secret="secret",
    sharepoint_site="https://example.sharepoint.com/sites/Test", sharepoint_folder="Проєкт/Telegram",
)


def msg(id, hour, text="текст", sender="Петро", out=False, reply_to=None, day=1):
    return Msg(id=id, date=datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc), sender=sender, text=text,
               out=out, reply_to=reply_to)


class ExportReader(FakeReader):
    def __init__(self, infos, msgs):
        super().__init__([], infos=infos)
        self.all_msgs = msgs
        self.export_calls = []

    async def export_messages(self, chat_id, min_id, limit):
        self.export_calls.append((chat_id, min_id, limit))
        return [m for m in self.all_msgs if m.id > min_id][:limit]


class FakeSP:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.uploads = 0

    async def download(self, path):
        return self.files.get(path)

    async def upload(self, path, data):
        self.uploads += 1
        self.files[path] = data


GROUP = make_info(chat_id=-1001234, title="Група проєкту", kind="group", channel_id=1234)


def make_log(tmp_path, msgs, settings=None, infos=(GROUP,), clock=lambda: NOW):
    s = settings or Settings(**EXPORT)
    state = State(tmp_path)
    state.data["owner_name"] = "Володимир"
    reader = ExportReader(list(infos), msgs)
    sp = FakeSP()
    return ChatLog(s, reader, sp, state, KYIV, clock=clock), reader, sp, state


# --- пошук чату ---
def test_find_chat_by_title_username_and_id():
    a = make_info(chat_id=-100, title="Група проєкту", kind="group")
    b = make_info(chat_id=5, title="Олена", username="olena")
    assert find_chat([a, b], "група ПРОЄКТУ") is a
    assert find_chat([a, b], "@Olena") is b
    assert find_chat([a, b], "-100") is a


def test_find_chat_explains_problems():
    a = make_info(chat_id=1, title="Робота")
    b = make_info(chat_id=2, title="Робота")
    with pytest.raises(ChatLogError, match="кілька"):
        find_chat([a, b], "Робота")
    with pytest.raises(ChatLogError, match="не знайдено"):
        find_chat([a], "Інше")


# --- формат ---
def test_format_message_quotes_text_and_links():
    m = msg(77, 7, text="рядок 1\n# не заголовок\n\nрядок 3", reply_to=70)
    out = format_message(m, GROUP, KYIV, "Володимир")
    assert out.startswith("**09:00 · Петро** · [#77](https://t.me/c/1234/77) · ↩ #70\n")
    assert "> # не заголовок\n>\n> рядок 3" in out
    mine = format_message(msg(78, 8, out=True, sender="Я"), GROUP, KYIV, "Володимир")
    assert "· Володимир**" in mine
    assert existing_ids(out + mine) == {77, 78}


def test_clean_folder_and_site_ref():
    assert clean_folder("/Shared Documents/Проєкт/Telegram/") == "Проєкт/Telegram"
    assert clean_folder("Проєкт/Telegram") == "Проєкт/Telegram"
    assert site_ref("https://example.sharepoint.com/sites/Test") == "example.sharepoint.com:/sites/Test"
    with pytest.raises(SharePointError):
        site_ref("https://example.sharepoint.com/")


# --- запис ---
async def test_run_writes_files_by_local_day_and_resumes(tmp_path):
    # 23:30 UTC 1 грудня — це вже 2 грудня за Києвом
    msgs = [msg(1, 8), msg(2, 21), Msg(id=3, date=datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc),
                                       sender="Микола", text="пізно")]
    log, reader, sp, state = make_log(tmp_path, msgs)
    text = await log.run()
    assert "записано 3" in text
    assert sorted(sp.files) == ["Проєкт/Telegram/2026-12/2026-12-01.md", "Проєкт/Telegram/2026-12/2026-12-02.md"]
    day1 = sp.files["Проєкт/Telegram/2026-12/2026-12-01.md"].decode()
    assert day1.startswith("# Група проєкту: 01.12.2026")
    assert existing_ids(day1) == {1, 2}
    assert state.data["chatlog"]["last_id"] == 3 and state.data["chatlog"]["total"] == 3

    # нове повідомлення дописується в той самий день, старі не дублюються
    reader.all_msgs.append(Msg(id=4, date=datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc), sender="Петро", text="ще"))
    assert "записано 1" in await log.run()
    assert reader.export_calls[-1][1] == 3
    day2 = sp.files["Проєкт/Telegram/2026-12/2026-12-02.md"].decode()
    assert existing_ids(day2) == {3, 4} and day2.count("# Група проєкту") == 1


async def test_no_duplicates_if_cursor_was_lost(tmp_path):
    log, reader, sp, state = make_log(tmp_path, [msg(1, 8), msg(2, 9)])
    await log.run()
    state.data["chatlog"]["last_id"] = 0  # наче програма впала між записом файлу і збереженням стану
    assert "записано 0" in await log.run()
    assert existing_ids(sp.files["Проєкт/Telegram/2026-12/2026-12-01.md"].decode()) == {1, 2}


async def test_state_on_disk_has_no_message_texts(tmp_path):
    log, *_ = make_log(tmp_path, [msg(1, 8, text="секретний зміст")])
    await log.run()
    assert "секретний зміст" not in (tmp_path / "state.json").read_text("utf-8")


async def test_batches_continue_history(tmp_path, monkeypatch):
    monkeypatch.setattr(cl, "BATCH", 2)
    log, reader, sp, state = make_log(tmp_path, [msg(i, 8) for i in range(1, 6)])
    assert "дописую далі" in await log.run()
    assert state.data["chatlog"]["more"] is True
    assert log.due(NOW + timedelta(minutes=3))  # стара історія — частіше, ніж щогодини
    await log.run()
    await log.run()
    assert state.data["chatlog"]["more"] is False and state.data["chatlog"]["total"] == 5


async def test_due_hourly(tmp_path):
    log, *_ = make_log(tmp_path, [msg(1, 8)])
    assert log.due(NOW)
    await log.run()
    assert not log.due(NOW + timedelta(minutes=30))
    assert log.due(NOW + timedelta(hours=1))


async def test_missing_settings_and_errors_are_reported(tmp_path):
    s = from_dict({**EXPORT, "ms_client_secret": ""})
    log, _, sp, state = make_log(tmp_path, [msg(1, 8)], settings=s)
    text = await log.run()
    assert "ms_client_secret" in text and not sp.files
    assert "ms_client_secret" in log.status_line()

    class BrokenSP(FakeSP):
        async def download(self, path):
            raise SharePointError("Немає права писати на сайт")

    log2, *_ = make_log(tmp_path / "b", [msg(1, 8)])
    log2.sp = BrokenSP()
    assert "Немає права" in await log2.run()
    assert log2.info.get("last_id", 0) == 0  # нічого не записано — наступного разу почне з початку


async def test_other_chat_resets_cursor(tmp_path):
    log, reader, sp, state = make_log(tmp_path, [msg(1, 8)])
    state.data["chatlog"] = {"chat_id": 999, "last_id": 50, "total": 50}
    await log.run()
    assert reader.export_calls[0][1] == 0 and state.data["chatlog"]["chat_id"] == GROUP.chat_id


# --- налаштування ---
def test_export_settings_parse():
    s = from_dict({**EXPORT, "sharepoint_site": "https://x.sharepoint.com/sites/A/", "sharepoint_folder": "/P/T/"})
    assert s.export_enabled and s.export_missing() == []
    assert s.sharepoint_site == "https://x.sharepoint.com/sites/A" and s.sharepoint_folder == "P/T"
    assert not from_dict({}).export_enabled and from_dict({}).export_missing() == []


# --- бот ---
class FakeBot:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, reply_markup=None, html=True):
        self.sent.append((chat_id, text))


async def test_export_command_and_status(tmp_path):
    log, reader, sp, state = make_log(tmp_path, [msg(1, 8)])
    svc = Service(Settings(**EXPORT), tmp_path, reader, FakeBot(), lambda: None, clock=lambda: NOW, chatlog=log)
    svc.state = state
    log.state = state
    state.data["owner_id"] = 42
    await svc.handle_update({"message": {"from": {"id": 42}, "text": "/export"}})
    for _ in range(50):
        if len(svc.bot.sent) >= 2:
            break
        await asyncio.sleep(0.01)
    assert "записано 1" in svc.bot.sent[-1][1]
    assert "Група проєкту" in svc.status_text()
    await svc.handle_update({"message": {"from": {"id": 42}, "text": "/help"}})
    assert "/export" in svc.bot.sent[-1][1]


# --- клієнт Graph на підставному сервері ---
@pytest.fixture
async def graph(aiohttp_server, monkeypatch):
    seen = {"files": {}, "tokens": 0, "paths": []}

    async def token(request):
        form = await request.post()
        assert form["client_secret"] == "secret" and form["grant_type"] == "client_credentials"
        seen["tokens"] += 1
        return web.json_response({"access_token": "tok", "expires_in": 3600})

    async def site(request):
        assert request.headers["Authorization"] == "Bearer tok"
        assert request.match_info["ref"] == "example.sharepoint.com:/sites/Test"
        return web.json_response({"id": "site-1"})

    async def item(request):
        path = request.match_info["path"]
        seen["paths"].append(request.raw_path)
        if request.method == "PUT":
            seen["files"][path] = await request.read()
            return web.json_response({"id": "x"}, status=201)
        if path in seen["files"]:
            return web.Response(body=seen["files"][path])
        return web.json_response({"error": {"code": "itemNotFound"}}, status=404)

    app = web.Application()
    app.router.add_post("/{tenant}/oauth2/v2.0/token", token)
    app.router.add_route("*", "/v1.0/sites/site-1/drive/root:/{path:.*}:/content", item)
    app.router.add_get("/v1.0/sites/{ref:.*}", site)
    server = await aiohttp_server(app)
    base = str(server.make_url(""))
    monkeypatch.setattr(spmod, "GRAPH", base + "/v1.0")
    monkeypatch.setattr(spmod, "TOKEN_URL", base + "/{tenant}/oauth2/v2.0/token")
    return seen


async def test_sharepoint_client_roundtrip(graph):
    import aiohttp

    async with aiohttp.ClientSession() as http:
        sp = SharePoint(http, "tenant", "client", "secret", "https://example.sharepoint.com/sites/Test")
        assert await sp.download("Проєкт/Telegram/2026-12/2026-12-01.md") is None
        await sp.upload("Проєкт/Telegram/2026-12/2026-12-01.md", "привіт".encode())
        assert (await sp.download("Проєкт/Telegram/2026-12/2026-12-01.md")).decode() == "привіт"
    assert graph["tokens"] == 1  # токен береться один раз і використовується повторно
    assert "%D0%9F" in graph["paths"][0]  # кирилиця в адресі закодована


async def test_sharepoint_bad_secret(aiohttp_server, monkeypatch):
    import aiohttp

    async def token(request):
        return web.json_response({"error": "invalid_client"}, status=401)

    app = web.Application()
    app.router.add_post("/{tenant}/oauth2/v2.0/token", token)
    server = await aiohttp_server(app)
    monkeypatch.setattr(spmod, "TOKEN_URL", str(server.make_url("")) + "/{tenant}/oauth2/v2.0/token")
    async with aiohttp.ClientSession() as http:
        sp = SharePoint(http, "tenant", "client", "bad", "https://example.sharepoint.com/sites/Test")
        with pytest.raises(SharePointError, match="ms_client_secret"):
            await sp.download("a.md")


async def test_page_shows_export_section(aiohttp_client, tmp_path):
    from web import make_app

    log, reader, sp, state = make_log(tmp_path, [msg(1, 8)])
    svc = Service(Settings(**EXPORT), tmp_path, reader, FakeBot(), lambda: None, clock=lambda: NOW, chatlog=log)
    client = await aiohttp_client(make_app(svc, allowed={"127.0.0.1"}))
    body = await (await client.get("/")).text()
    assert "Запис чату в SharePoint" in body and "Група проєкту" in body and "Записати зараз" in body
