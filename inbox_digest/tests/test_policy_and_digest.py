from datetime import datetime

from conftest import make_chat
from digest import MESSAGE_LIMIT, build_digest, chat_link, decide, digest_items, keyboard, prefs_keyboard
from model import Decision, Verdict
from settings import Settings


def v(cat, source="model", **kw):
    return Verdict(category=cat, summary="s", source=source, **kw)


def test_private_noise_never_auto_read(settings):
    d = decide(make_chat(kind="private"), v("noise"), "", settings)
    assert d.verdict.category == "noise" and not d.auto_read


def test_group_channel_bot_noise_auto_read(settings):
    for kind in ("group", "channel", "bot"):
        assert decide(make_chat(kind=kind), v("noise"), "", settings).auto_read


def test_settings_can_switch_off_auto_read():
    s = Settings(auto_read_groups=False)
    assert not decide(make_chat(kind="group"), v("noise"), "", s).auto_read


def test_mention_is_never_noise(settings):
    d = decide(make_chat(kind="group", mentions=1), v("noise"), "", settings)
    assert d.verdict.category == "brief" and not d.auto_read


def test_fallback_never_marks(settings):
    assert not decide(make_chat(kind="channel"), v("noise", source="fallback"), "", settings).auto_read


def test_prefs_override_model(settings):
    d = decide(make_chat(kind="group"), v("noise"), "important", settings)
    assert d.verdict.category == "read" and d.verdict.source == "pref" and not d.auto_read
    d = decide(make_chat(kind="group"), v("read", urgent=True), "noise", settings)
    assert d.verdict.category == "noise" and d.auto_read and not d.verdict.urgent


def test_links():
    assert chat_link(make_chat(kind="private", username="ivan")) == "https://t.me/ivan"
    assert chat_link(make_chat(kind="private", chat_id=77)) == "tg://user?id=77"
    assert chat_link(make_chat(kind="group", chat_id=-1001234, channel_id=1234)) == "https://t.me/c/1234/100"
    assert chat_link(make_chat(kind="group", chat_id=-55)) is None


def test_digest_escapes_and_sections(settings):
    chats = [
        make_chat(1, "private", title="<script>Іван</script>"),
        make_chat(-1001, "group", title="Робоча група", channel_id=1),
        make_chat(-1002, "channel", title="Новини", channel_id=2),
    ]
    decisions = [
        Decision(chats[0], Verdict("read", "Просить <акт>", "підписати", True)),
        Decision(chats[1], Verdict("brief", "обговорюють графік")),
        Decision(chats[2], Verdict("noise", "реклама"), auto_read=True, marked=True),
    ]
    texts = build_digest(decisions, datetime(2026, 12, 1, 7, 30), [])
    body = "\n".join(texts)
    assert "<script>" not in body and "&lt;script&gt;" in body
    assert "Прочитати самому" in body and "❗" in body and "&lt;акт&gt;" in body
    assert "Коротко" in body and "Позначив прочитаними: Новини" in body
    assert "1 грудня, 07:30" in body


def test_digest_splits_long_text(settings):
    decisions = [
        Decision(make_chat(i, "group", title=f"Група {i}"), Verdict("brief", "х" * 300)) for i in range(1, 60)
    ]
    texts = build_digest(decisions, datetime(2026, 12, 1, 7, 30), [])
    assert len(texts) > 1
    assert all(len(t) <= MESSAGE_LIMIT for t in texts)


def test_empty_digest():
    assert "Непрочитаних немає" in build_digest([], datetime(2026, 12, 1, 7, 30), [])[0]


def test_keyboard_counts_only_unmarked():
    decisions = [
        Decision(make_chat(1, "private"), Verdict("noise")),
        Decision(make_chat(2, "channel"), Verdict("noise"), marked=True),
        Decision(make_chat(3, "group"), Verdict("brief")),
    ]
    items = digest_items(decisions)
    assert "messages" not in items[0] and "summary" not in items[0]  # тексти не зберігаємо
    kb = keyboard(5, items)
    labels = [row[0]["text"] for row in kb["inline_keyboard"]]
    assert labels[0].endswith("(1)") and "Коротко" in labels[1]
    assert all(len(row[0]["callback_data"].encode()) <= 64 for row in kb["inline_keyboard"])


def test_prefs_keyboard_limits_and_labels():
    items = [{"chat_id": i, "title": "Дуже довга назва чату номер " + str(i)} for i in range(60)]
    kb = prefs_keyboard(9, items, {3: "important"})
    assert len(kb["inline_keyboard"]) == 40
    assert "⭐" in kb["inline_keyboard"][3][0]["text"]
