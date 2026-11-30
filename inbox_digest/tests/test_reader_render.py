from datetime import datetime, timezone
from types import SimpleNamespace

from tg_reader import TEXT_LIMIT, media_label, render


def msg(**kw):
    base = dict(id=7, date=datetime(2026, 12, 1, tzinfo=timezone.utc), message="", sender=None,
                post_author=None, mentioned=False, fwd_from=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_media_labels():
    assert media_label(msg(voice=True, file=SimpleNamespace(duration=23))) == "голосове 23 с"
    assert media_label(msg(photo=True)) == "фото"
    assert media_label(msg(document=True, file=SimpleNamespace(name="акт.pdf"))) == "файл акт.pdf"
    assert media_label(msg()) == ""


def test_render_text_sender_and_limits():
    m = render(msg(message="x" * (TEXT_LIMIT + 50), post_author="Редакція", mentioned=True, fwd_from=object()))
    assert m.text.startswith("[переслано] ") and m.text.endswith("…")
    assert m.sender == "Редакція" and m.mentions_me
