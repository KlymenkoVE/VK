import json
from datetime import datetime
from zoneinfo import ZoneInfo

from service import due, next_run
from settings import DEFAULT_MODEL, from_dict, load

KYIV = ZoneInfo("Europe/Kyiv")


def test_defaults_when_no_file(tmp_path):
    s = load(tmp_path / "options.json")
    assert s.model == DEFAULT_MODEL
    assert s.digest_time == "07:30"
    assert not s.telegram_ready
    assert s.missing() == ["telegram_api_id", "telegram_api_hash", "bot_token", "anthropic_api_key"]


def test_parses_ha_options(tmp_path):
    p = tmp_path / "options.json"
    p.write_text(json.dumps({
        "telegram_api_id": 12345, "telegram_api_hash": " abc ", "bot_token": "1:x",
        "anthropic_api_key": "k", "digest_time": "06:45", "effort": "HIGH", "max_chats": 9999,
        "unknown_field": 1,
    }))
    s = load(p)
    assert s.telegram_ready and s.telegram_api_hash == "abc"
    assert s.digest_time == "06:45" and s.effort == "high"
    assert s.max_chats == 500
    assert s.missing() == []


def test_bad_values_fall_back():
    s = from_dict({"digest_time": "25:00", "effort": "turbo", "telegram_api_id": "abc", "messages_per_chat": "x"})
    assert s.digest_time == "07:30" and s.effort == "low"
    assert s.telegram_api_id is None and s.messages_per_chat == 15


def test_due_once_per_day_with_catch_up():
    at = lambda h, m: datetime(2026, 12, 1, h, m, tzinfo=KYIV)  # noqa: E731
    assert not due(at(7, 29), "07:30", None)
    assert due(at(7, 30), "07:30", None)
    assert due(at(10, 0), "07:30", "2026-11-30")  # HA вмикався пізніше — наздоганяємо
    assert not due(at(12, 0), "07:30", None)  # надто пізно, чекаємо завтра
    assert not due(at(7, 31), "07:30", "2026-12-01")  # уже був сьогодні


def test_next_run():
    now = datetime(2026, 12, 1, 8, 0, tzinfo=KYIV)
    assert next_run(now, "07:30", "2026-12-01").day == 2
    assert next_run(now, "07:30", None) == datetime(2026, 12, 1, 7, 30, tzinfo=KYIV)
    assert next_run(datetime(2026, 12, 1, 6, 0, tzinfo=KYIV), "07:30", None).day == 1
