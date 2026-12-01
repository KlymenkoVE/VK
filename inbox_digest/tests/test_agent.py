from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from agent import MAX_STEPS, TOOLS, Agent, AgentTools, PendingAction
from classify import Usage
from conftest import FakeBot, FakeReader, make_info, make_msg
from service import Service, action_card, split_text
from settings import Settings

TZ = ZoneInfo("Europe/Kyiv")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


def usage(inp=1000, out=200, cr=0, cw=0, iterations=None):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=cr,
                           cache_creation_input_tokens=cw, iterations=iterations)


def text_resp(text, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=text)], usage=usage())


def tool_resp(*calls):
    blocks = [SimpleNamespace(type="thinking", thinking="", signature="sig")]
    for i, (name, inp) in enumerate(calls):
        blocks.append(SimpleNamespace(type="tool_use", id=f"tu{i}", name=name, input=inp))
    return SimpleNamespace(stop_reason="tool_use", content=blocks, usage=usage())


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FakeClient:
    def __init__(self, responses):
        self.beta = SimpleNamespace(messages=FakeMessages(responses))


def make_agent(responses, reader=None, model="claude-opus-5-5", about=""):
    reader = reader or FakeReader(infos=[make_info(1, "Олена"), make_info(-1001, "Будинок", "group", channel_id=1001)])
    client = FakeClient(responses)
    return Agent(client, model, "medium", about, reader, TZ), client.beta.messages, reader


async def test_tool_loop_reads_chat_and_answers():
    reader = FakeReader(infos=[make_info(1, "Олена", read_inbox_max_id=1, read_outbox_max_id=0)],
                        history={1: [make_msg(1, "Коли зустрінемось?"), make_msg(2, "Завтра", "Я", out=True),
                                     make_msg(3, "Ок, о 18?")]})
    ag, api, _ = make_agent([tool_resp(("read_chat", {"chat_id": 1, "limit": 10})), text_resp("Олена питає про 18:00.")],
                            reader)
    reply = await ag.ask("що пише Олена?", NOW)
    assert reply.text == "Олена питає про 18:00."
    assert reply.steps == 2 and not reply.actions
    # друге звернення до API несе результат інструмента з текстами й позначками
    second = api.calls[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    result = second[2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu0" and "is_error" not in result
    assert "Ок, о 18? [непрочитане]" in result["content"]
    assert "Я: Завтра [ще не прочитав]" in result["content"]
    # відповідь моделі (з блоком мислення) повернуто в історію без змін
    assert second[1]["content"][0].type == "thinking"
    assert len(ag.history) == 4


async def test_request_shape_caching_and_fallbacks():
    ag, api, _ = make_agent([text_resp("Привіт")], about="Я Володимир")
    await ag.ask("привіт", NOW)
    kw = api.calls[0]
    assert kw["model"] == "claude-opus-5-5" and kw["tools"] is TOOLS
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert kw["cache_control"] == {"type": "ephemeral"}
    assert kw["system"][-1]["cache_control"] == {"type": "ephemeral"} and "Я Володимир" in kw["system"][-1]["text"]
    assert kw["output_config"] == {"effort": "medium"}
    assert "thinking" not in kw and "tool_choice" not in kw
    first = kw["messages"][0]["content"][0]["text"]
    assert first.startswith("[Вт 01.12.2026 09:00]") and first.endswith("\nпривіт")


async def test_haiku_has_no_fallbacks():
    ag, api, _ = make_agent([text_resp("ок")], model="claude-haiku-5-5")
    await ag.ask("привіт", NOW)
    assert "fallbacks" not in api.calls[0] and "betas" not in api.calls[0]


async def test_conversation_is_append_only_and_events_go_into_next_question():
    ag, api, _ = make_agent([text_resp("перша"), text_resp("друга")])
    await ag.ask("раз", NOW)
    ag.note("власник надіслав чернетку в «Олена»")
    await ag.ask("два", NOW + timedelta(minutes=5))
    second = api.calls[1]["messages"]
    assert second[0] == api.calls[0]["messages"][0]  # префікс розмови не змінився
    assert "[Подія: власник надіслав чернетку в «Олена»]" in second[2]["content"][0]["text"]


async def test_idle_conversation_restarts():
    ag, api, _ = make_agent([text_resp("перша"), text_resp("друга")])
    await ag.ask("раз", NOW)
    reply = await ag.ask("два", NOW + timedelta(minutes=31))
    assert reply.restarted
    assert len(api.calls[1]["messages"]) == 1


async def test_draft_creates_card_but_never_sends():
    ag, api, reader = make_agent([
        tool_resp(("draft_message", {"chat_id": 1, "text": "Буду о 18:00", "reply_to_message_id": 3})),
        text_resp("Підготував чернетку."),
    ])
    reply = await ag.ask("відповідай Олені, що буду о 18", NOW)
    assert reader.sent == []
    [act] = reply.actions
    assert act.kind == "send" and act.chat_id == 1 and act.text == "Буду о 18:00" and act.reply_to == 3


async def test_too_long_draft_is_rejected():
    from agent import DRAFT_LIMIT
    ag, api, reader = make_agent([tool_resp(("draft_message", {"chat_id": 1, "text": "я" * (DRAFT_LIMIT + 1)})),
                                  text_resp("Скоротив.")])
    reply = await ag.ask("напиши Олені довгий лист", NOW)
    assert api.calls[1]["messages"][2]["content"][0]["is_error"] is True and not reply.actions


async def test_draft_to_unknown_chat_is_an_error_for_the_model():
    ag, api, _ = make_agent([tool_resp(("draft_message", {"chat_id": 777, "text": "Привіт"})), text_resp("Не знайшов.")])
    reply = await ag.ask("напиши Петру", NOW)
    result = api.calls[1]["messages"][2]["content"][0]
    assert result["is_error"] is True and not reply.actions


async def test_bad_tool_input_is_reported_not_raised():
    ag, api, _ = make_agent([
        tool_resp(("read_chat", {"chat_id": "abc"}), ("search_messages", {"query": ""}), ("nope", {})),
        text_resp("Вибач."),
    ])
    await ag.ask("щось", NOW)
    results = api.calls[1]["messages"][2]["content"]
    assert [r.get("is_error") for r in results] == [True, True, True]


async def test_mark_read_group_direct_private_needs_button():
    reader = FakeReader(infos=[make_info(1, "Олена", unread=2, top_id=50),
                               make_info(-1001, "Будинок", "group", unread=9, top_id=70)])
    ag, api, _ = make_agent([
        tool_resp(("mark_read", {"chat_id": -1001}), ("mark_read", {"chat_id": 1})),
        text_resp("Готово."),
    ], reader)
    reply = await ag.ask("познач прочитаними будинок і Олену", NOW)
    assert reader.marked == [(-1001, 70)]
    [act] = reply.actions
    assert act.kind == "read" and act.chat_id == 1 and act.max_id == 50


async def test_search_passes_since_and_formats_links():
    reader = FakeReader(infos=[make_info(-1001, "Будинок", "group", channel_id=1001)],
                        found=[(-1001, "Будинок", make_msg(55, "оплата за ліфт", "Петро"))])
    ag, api, _ = make_agent([tool_resp(("search_messages", {"query": "оплата", "days": 7})), text_resp("Знайшов.")],
                            reader)
    await ag.ask("що про оплату?", NOW)
    assert reader.calls[0][4] == NOW - timedelta(days=7)
    content = api.calls[1]["messages"][2]["content"][0]["content"]
    assert "https://t.me/c/1001/55" in content and "Петро: оплата за ліфт" in content


async def test_budget_exhausted_stops_before_calling_api():
    ag, api, _ = make_agent([text_resp("не має дійти")])
    reply = await ag.ask("привіт", NOW, budget_usd=0.0)
    assert "ліміт" in reply.text and api.calls == [] and ag.history == []


async def test_budget_stops_mid_loop():
    ag, api, _ = make_agent([tool_resp(("list_unread", {})), text_resp("не має дійти")])
    # перший крок коштує ≈ $0.008 (1000 вх. × $4 + 200 вих. × $20 за 1 млн)
    reply = await ag.ask("що нового?", NOW, budget_usd=0.005)
    assert "ліміт" in reply.text and len(api.calls) == 1 and ag.history == []


async def test_refusal_and_max_tokens_reset_conversation():
    ag, api, _ = make_agent([text_resp("", stop="refusal")])
    reply = await ag.ask("щось", NOW)
    assert "відмовився" in reply.text and ag.history == []
    ag2, _, _ = make_agent([text_resp("обрізано", stop="max_tokens")])
    reply2 = await ag2.ask("щось", NOW)
    assert "задовгою" in reply2.text and ag2.history == []


async def test_api_error_is_explained():
    import anthropic
    # Відповідь-заглушка з тим, що читає конструктор помилки SDK.
    resp = SimpleNamespace(request=None, status_code=401, headers={})
    err = anthropic.AuthenticationError("bad key", response=resp, body=None)
    ag, api, _ = make_agent([err])
    reply = await ag.ask("привіт", NOW)
    assert "Ключ Claude API" in reply.text and ag.history == []


async def test_step_limit():
    ag, api, _ = make_agent([tool_resp(("list_unread", {})) for _ in range(MAX_STEPS)])
    reply = await ag.ask("копай глибше", NOW)
    assert len(api.calls) == MAX_STEPS and "кроків" in reply.text and ag.history == []


async def test_list_unread_hides_archive_and_orders_mentions_first():
    reader = FakeReader(infos=[
        make_info(1, "Олена", unread=1, last_date=NOW),
        make_info(2, "Шеф", unread=1, mentions=1, last_date=NOW - timedelta(hours=1)),
        make_info(3, "Архів", unread=5, archived=True),
        make_info(4, "Тиша", unread=0),
    ])
    tools = AgentTools(reader, TZ, NOW)
    text, err = await tools.run("list_unread", {})
    assert not err
    lines = text.splitlines()
    assert "«Шеф»" in lines[1] and "«Олена»" in lines[2] and "Архів" not in text and "Тиша" not in text


async def test_read_chat_dates_are_owner_local():
    reader = FakeReader(infos=[make_info(1, "Олена")], history={1: [make_msg(1)]})
    tools = AgentTools(reader, TZ, NOW)
    await tools.run("read_chat", {"chat_id": 1, "after": "2026-11-30 18:00"})
    assert reader.calls[0][4] == datetime(2026, 11, 30, 18, 0, tzinfo=TZ)
    text, err = await tools.run("read_chat", {"chat_id": 1, "before": "вчора"})
    assert err and "не розумію дату" in text


def test_usage_counts_cache_and_fallback_iterations():
    u = Usage()
    u.add(usage(inp=1000, out=100, cr=10_000, cw=2000))
    assert u.cost("claude-opus-5-5") == pytest.approx((1000 + 2000 * 1.25 + 10_000 * 0.05) * 4 / 1e6 + 100 * 20 / 1e6)
    u2 = Usage()
    u2.add(usage(inp=5, out=5, iterations=[usage(inp=100, out=0), usage(inp=200, out=50)]))
    assert (u2.input_tokens, u2.output_tokens) == (300, 50)


def test_split_text_respects_limit():
    text = "\n".join("рядок " + str(i) * 50 for i in range(200))
    parts = split_text(text, 1000)
    assert all(len(p) <= 1000 for p in parts) and "\n".join(parts) == text
    assert split_text("x" * 2500, 1000) == ["x" * 1000, "x" * 1000, "x" * 500]


def test_card_escapes_html():
    a = PendingAction(id="ab", kind="send", chat_id=1, title="<Олена>", chat_kind="private", text="1 < 2 & 3")
    card = action_card(a)
    assert "&lt;Олена&gt;" in card and "1 &lt; 2 &amp; 3" in card


# --- бот: запитання, картки, кнопки ---

class FakeAgent:
    def __init__(self, reply=None, exc=None):
        self.reply = reply
        self.exc = exc
        self.asked = []
        self.notes = []
        self.resets = 0

    async def ask(self, question, now, budget_usd=None):
        self.asked.append((question, budget_usd))
        if self.exc:
            raise self.exc
        return self.reply

    def note(self, text):
        self.notes.append(text)

    def reset(self):
        self.resets += 1


def make_service(tmp_path, fake_agent, limit=3.0):
    s = Settings(telegram_api_id=1, telegram_api_hash="h", bot_token="t", anthropic_api_key="k",
                 agent_daily_limit_usd=limit)
    reader = FakeReader(infos=[make_info(1, "Олена")])
    bot = FakeBot()
    svc = Service(s, tmp_path, reader, bot, lambda: None, clock=lambda: NOW, agent_factory=lambda tz: fake_agent)
    svc.state.data["owner_id"] = 42
    return svc, reader, bot


def owner_msg(text, uid=42):
    return {"message": {"from": {"id": uid}, "chat": {"id": uid}, "text": text}}


def press(data, uid=42):
    return {"callback_query": {"id": "cb", "from": {"id": uid}, "data": data,
                               "message": {"chat": {"id": uid}, "message_id": 7}}}


def draft(aid="a1"):
    return PendingAction(id=aid, kind="send", chat_id=1, title="Олена", chat_kind="private", text="Буду о 18",
                         created=NOW)


async def test_question_goes_to_agent_and_cards_are_sent(tmp_path):
    from agent import AgentReply
    fake = FakeAgent(AgentReply("Ось чернетка.", [draft()], cost=0.031))
    svc, reader, bot = make_service(tmp_path, fake)
    await svc.handle_update(owner_msg("відповідай Олені"))
    assert svc.agent_busy is True
    for t in list(svc._tasks):
        await t
    assert fake.asked[0][0] == "відповідай Олені" and fake.asked[0][1] == pytest.approx(3.0)
    texts = [t for _, t, _ in bot.sent]
    assert texts[0].startswith("Ось чернетка.") and "≈ $0.03" in texts[0]
    assert "Чернетка від вашого імені" in texts[1] and bot.sent[1][2]["inline_keyboard"][0][0]["callback_data"] == "ac:s:a1"
    assert "a1" in svc.actions and reader.sent == []
    assert svc.state.data["agent_day"]["questions"] == 1 and svc.state.data["agent_day"]["usd"] == pytest.approx(0.031)
    assert svc.agent_busy is False


async def test_strangers_cannot_talk_to_agent_or_press(tmp_path):
    fake = FakeAgent()
    svc, reader, bot = make_service(tmp_path, fake)
    svc.actions["a1"] = draft()
    await svc.handle_update(owner_msg("привіт", uid=5))
    await svc.handle_update(press("ac:s:a1", uid=5))
    assert fake.asked == [] and reader.sent == [] and bot.sent == [] and bot.answers == ["Немає доступу"]


async def test_send_button_sends_once(tmp_path):
    fake = FakeAgent()
    svc, reader, bot = make_service(tmp_path, fake)
    svc._agent = fake
    svc.actions["a1"] = draft()
    await svc.handle_update(press("ac:s:a1"))
    await svc.handle_update(press("ac:s:a1"))
    assert reader.sent == [(1, "Буду о 18", None)]
    assert bot.answers[1] == "Ця картка вже недійсна."
    assert "✅ Надіслано о 09:00" in bot.edits[0]
    assert fake.notes == ["власник надіслав чернетку в «Олена»"]


async def test_cancel_button_does_not_send(tmp_path):
    fake = FakeAgent()
    svc, reader, bot = make_service(tmp_path, fake)
    svc._agent = fake
    svc.actions["a1"] = draft()
    await svc.handle_update(press("ac:x:a1"))
    assert reader.sent == [] and "✖️ Скасовано" in bot.edits[0] and "a1" not in svc.actions


async def test_expired_card_is_rejected(tmp_path):
    svc, reader, bot = make_service(tmp_path, FakeAgent())
    old = draft()
    old.created = NOW - timedelta(hours=25)
    svc.actions["a1"] = old
    await svc.handle_update(press("ac:s:a1"))
    assert reader.sent == [] and bot.answers == ["Ця картка вже недійсна."]


async def test_failed_send_keeps_card(tmp_path):
    svc, reader, bot = make_service(tmp_path, FakeAgent())

    async def boom(*a, **k):
        raise RuntimeError("flood")
    reader.send = boom
    svc.actions["a1"] = draft()
    await svc.handle_update(press("ac:s:a1"))
    assert "a1" in svc.actions and bot.answers[0].startswith("Не вдалося")


async def test_new_command_resets_and_zero_limit_disables(tmp_path):
    fake = FakeAgent()
    svc, reader, bot = make_service(tmp_path, fake, limit=0)
    svc._agent = fake
    await svc.handle_update(owner_msg("/new"))
    assert fake.resets == 1
    await svc.ask_agent(42, "привіт")
    assert fake.asked == [] and "вимкнено" in bot.sent[-1][1]


async def test_budget_left_uses_today_spend(tmp_path):
    svc, reader, bot = make_service(tmp_path, FakeAgent())
    svc.state.data["agent_day"] = {"date": NOW.date().isoformat(), "usd": 2.5, "questions": 3}
    assert svc.agent_budget_left() == pytest.approx(0.5)
    svc.state.data["agent_day"] = {"date": "2026-11-30", "usd": 9.0, "questions": 30}
    assert svc.agent_budget_left() == pytest.approx(3.0)


async def test_agent_crash_is_reported_and_unlocks(tmp_path):
    fake = FakeAgent(exc=RuntimeError("x"))
    svc, reader, bot = make_service(tmp_path, fake)
    svc.agent_busy = True
    await svc.ask_agent(42, "привіт")
    assert fake.resets == 1 and "пішло не так" in bot.sent[-1][1] and svc.agent_busy is False
