"""Сторінка програми в інтерфейсі Home Assistant (Ingress): стан, вхід у Telegram, запуск.

Відкривається лише через Home Assistant: інші адреси отримують 403.
Номер, код і пароль вводить власник; пароль і код нікуди не зберігаються.
"""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import datetime
from html import escape

from aiohttp import web

from service import Service
from settings import VERSION
from tg_reader import LoginError

INGRESS_IPS = frozenset({"172.30.32.2"})

CSS = """
body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:720px;margin:24px auto;padding:0 16px;
color:#1c1c1c;background:#fafafa;line-height:1.45}
h1{font-size:22px}h2{font-size:17px;margin-top:28px}
.card{background:#fff;border:1px solid #e3e3e3;border-radius:10px;padding:14px 16px;margin:12px 0}
.ok{color:#1b7f3b}.bad{color:#b3261e}.muted{color:#666;font-size:14px}
input{font-size:16px;padding:8px;border:1px solid #bbb;border-radius:6px;width:240px}
button{font-size:15px;padding:8px 14px;border:0;border-radius:6px;background:#03a9f4;color:#fff;cursor:pointer}
button.secondary{background:#e0e0e0;color:#222}.flash{background:#fff8e1;border-color:#ffe082}
@media (prefers-color-scheme: dark){body{background:#111;color:#e8e8e8}.card{background:#1c1c1c;border-color:#333}
.muted{color:#aaa}input{background:#222;color:#eee;border-color:#555}.flash{background:#3a3000;border-color:#665500}
button.secondary{background:#333;color:#eee}}
"""

FIELD_NAMES = {
    "telegram_api_id": "api_id з my.telegram.org",
    "telegram_api_hash": "api_hash з my.telegram.org",
    "bot_token": "токен особистого бота від @BotFather",
    "anthropic_api_key": "ключ Claude API",
}


@dataclass
class PageState:
    allowed: frozenset
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    flash: str = ""


SERVICE = web.AppKey("service", Service)
PAGE = web.AppKey("page", PageState)


def make_app(service: Service, allowed=INGRESS_IPS) -> web.Application:
    app = web.Application(middlewares=[_guard])
    app[SERVICE] = service
    app[PAGE] = PageState(allowed=frozenset(allowed))
    app.router.add_get("/", page)
    app.router.add_post("/login/phone", login_phone)
    app.router.add_post("/login/code", login_code)
    app.router.add_post("/login/password", login_password)
    app.router.add_post("/logout", logout)
    app.router.add_post("/run", run_now)
    app.router.add_post("/export", export_now)
    return app


@web.middleware
async def _guard(request: web.Request, handler):
    page_state = request.app[PAGE]
    if request.remote not in page_state.allowed:
        raise web.HTTPForbidden(text="Сторінка відкривається лише через Home Assistant.")
    if request.method == "POST":
        form = await request.post()  # aiohttp кешує форму — обробник прочитає її ще раз безкоштовно
        if not secrets.compare_digest(str(form.get("csrf", "")), page_state.csrf):
            raise web.HTTPForbidden(text="Сторінка застаріла — оновіть її.")
    resp = await handler(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _back(request: web.Request, flash: str = "") -> web.HTTPSeeOther:
    request.app[PAGE].flash = flash
    base = request.headers.get("X-Ingress-Path", "")
    return web.HTTPSeeOther(location=base + "/")


def _form(request: web.Request, action: str, inner: str, button: str, cls: str = "") -> str:
    csrf = request.app[PAGE].csrf
    return (
        f'<form method="post" action="{action}"><input type="hidden" name="csrf" value="{csrf}">'
        f'{inner} <button class="{cls}">{escape(button)}</button></form>'
    )


async def page(request: web.Request) -> web.Response:
    svc: Service = request.app[SERVICE]
    s = svc.settings
    parts = [f"<h1>☀️ Ранковий розбір</h1><p class='muted'>Версія {VERSION}</p>"]

    flash = request.app[PAGE].flash
    request.app[PAGE].flash = ""
    if flash:
        parts.append(f"<div class='card flash'>{escape(flash)}</div>")
    if svc.last_error:
        parts.append(f"<div class='card bad'>⚠️ {escape(svc.last_error)}</div>")

    # Налаштування
    missing = s.missing()
    rows = []
    for key, label in FIELD_NAMES.items():
        ok = key not in missing
        rows.append(f"<div>{'✅' if ok else '❌'} {escape(label)}</div>")
    hint = "" if not missing else (
        "<p class='muted'>Заповніть поля у вкладці «Конфігурація» цієї програми й перезапустіть її.</p>"
    )
    parts.append(f"<h2>1. Налаштування</h2><div class='card'>{''.join(rows)}{hint}"
                 f"<div class='muted'>Модель: {escape(s.model)}, розбір щодня о {escape(s.digest_time)}</div></div>")

    # Telegram
    parts.append("<h2>2. Ваш Telegram</h2><div class='card'>")
    reader = svc.reader
    if not reader:
        parts.append("<p>Спершу заповніть api_id і api_hash.</p>")
    else:
        try:
            authorized = await reader.is_authorized()
        except Exception as e:  # noqa: BLE001
            authorized = False
            parts.append(f"<p class='bad'>Немає зв'язку з Telegram: {escape(type(e).__name__)}</p>")
        if authorized:
            name = svc.state.data.get("owner_name") or ""
            parts.append(f"<p class='ok'>✅ Увійшли як <b>{escape(name)}</b>.</p>")
            parts.append(_form(request, "logout", "", "Вийти з Telegram", "secondary"))
            parts.append("<p class='muted'>Сеанс зберігається лише на цьому Home Assistant. "
                         "Його також видно й можна завершити в Telegram: Налаштування → Пристрої.</p>")
        else:
            step = reader.waiting_for
            if step == "phone":
                parts.append("<p>Введіть номер телефону вашого Telegram. Telegram надішле код у застосунок.</p>")
                parts.append(_form(request, "login/phone",
                                   '<input name="phone" placeholder="+380…" autocomplete="tel" required>', "Отримати код"))
            elif step == "code":
                parts.append("<p>Введіть код, який Telegram надіслав у застосунок.</p>")
                parts.append(_form(request, "login/code",
                                   '<input name="code" inputmode="numeric" autocomplete="one-time-code" required>', "Увійти"))
            else:
                parts.append("<p>Увімкнено двоетапну перевірку — введіть хмарний пароль Telegram.</p>")
                parts.append(_form(request, "login/password",
                                   '<input name="password" type="password" autocomplete="current-password" required>', "Увійти"))
    parts.append("</div>")

    # Бот і розбір
    parts.append("<h2>3. Бот і розбір</h2><div class='card'>")
    if svc.state.data.get("bot_started"):
        parts.append("<p class='ok'>✅ Бот на зв'язку з вами.</p>")
    else:
        parts.append("<p>Відкрийте свого особистого бота в Telegram і натисніть «Старт» — тоді він зможе надсилати зведення.</p>")
    last = svc.state.data.get("last_run")
    if last:
        at = datetime.fromisoformat(last["at"]).astimezone(svc.tz)
        cost = f", ≈ ${last['cost_usd']:.2f}" if last.get("cost_usd") is not None else ""
        parts.append(
            f"<p>Останній розбір: {at:%d.%m %H:%M} — {last['chats']} чатів ({last['unread']} повідомлень): "
            f"прочитати {last['read']}, коротко {last['brief']}, шум {last['noise']}; "
            f"позначено прочитаними {last['marked']}.<br>"
            f"<span class='muted'>Claude: {last['input_tokens']} токенів на вході, "
            f"{last['output_tokens']} на виході{cost}.</span></p>"
        )
    parts.append(f"<p>Наступний розбір: {svc.next_run_at():%d.%m о %H:%M}.</p>")
    day = svc.agent_day()
    parts.append(
        f"<p>Помічник у боті сьогодні: {day['questions']} запитань, ≈ ${day['usd']:.2f} "
        f"з денного ліміту ${s.agent_daily_limit_usd:.2f}.</p>"
    )
    if svc.running:
        parts.append("<p>⏳ Розбір іде…</p>")
    else:
        parts.append(_form(request, "run", "", "Розібрати зараз"))
    parts.append("</div>")

    # Запис вибраного чату в SharePoint (необов'язково)
    if svc.chatlog:
        parts.append("<h2>4. Запис чату в SharePoint</h2><div class='card'>")
        missing = s.export_missing()
        if missing:
            parts.append(f"<p class='bad'>Не заповнено: {escape(', '.join(missing))}.</p>")
        parts.append(f"<p>Чат: <b>{escape(s.export_chat)}</b>. Нові повідомлення дописуються щогодини.</p>")
        parts.append(f"<p>{escape(svc.chatlog.status_line())}</p>")
        if svc.chatlog.running:
            parts.append("<p>⏳ Запис іде…</p>")
        else:
            parts.append(_form(request, "export", "", "Записати зараз", "secondary"))
        parts.append("</div>")

    html = (f"<!doctype html><html lang='uk'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Ранковий розбір</title><style>{CSS}</style></head><body>{''.join(parts)}</body></html>")
    return web.Response(text=html, content_type="text/html")


async def login_phone(request: web.Request):
    svc: Service = request.app[SERVICE]
    try:
        await svc.reader.send_code(str((await request.post()).get("phone", "")))
    except LoginError as e:
        raise _back(request, str(e))
    raise _back(request, "Код надіслано у ваш Telegram.")


async def login_code(request: web.Request):
    svc: Service = request.app[SERVICE]
    try:
        done = await svc.reader.sign_in_code(str((await request.post()).get("code", "")))
    except LoginError as e:
        raise _back(request, str(e))
    if done:
        await svc.refresh_owner()
        raise _back(request, "Готово, ви увійшли.")
    raise _back(request, "Потрібен пароль двоетапної перевірки.")


async def login_password(request: web.Request):
    svc: Service = request.app[SERVICE]
    try:
        await svc.reader.sign_in_password(str((await request.post()).get("password", "")))
    except LoginError as e:
        raise _back(request, str(e))
    await svc.refresh_owner()
    raise _back(request, "Готово, ви увійшли.")


async def logout(request: web.Request):
    svc: Service = request.app[SERVICE]
    await svc.reader.log_out()
    svc.forget_owner()
    raise _back(request, "Ви вийшли з Telegram на цьому Home Assistant.")


async def run_now(request: web.Request):
    svc: Service = request.app[SERVICE]
    if svc.running:
        raise _back(request, "Розбір уже йде.")
    svc.spawn(svc.run_digest("manual"))
    raise _back(request, "Запущено — зведення прийде в бот за хвилину-дві.")


async def export_now(request: web.Request):
    svc: Service = request.app[SERVICE]
    if not svc.chatlog:
        raise _back(request, "Запис чату вимкнено: вкажіть export_chat у налаштуваннях.")
    if svc.chatlog.running:
        raise _back(request, "Запис чату вже йде.")
    svc.spawn(svc.chatlog.run())
    raise _back(request, "Запущено — оновіть сторінку за хвилину.")
