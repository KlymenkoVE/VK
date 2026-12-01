"""Налаштування програми.

Home Assistant записує вкладку «Конфігурація» програми у /data/options.json.
Секрети (ключі, токени) живуть лише там і ніколи не пишуться в журнал.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, fields
from pathlib import Path

VERSION = "0.3.0"
DATA_DIR = Path(os.environ.get("INBOX_DATA_DIR", "/data"))
DEFAULT_MODEL = "claude-opus-5-5"
EFFORTS = ("low", "medium", "high")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class Settings:
    telegram_api_id: int | None = None
    telegram_api_hash: str = ""
    bot_token: str = ""
    anthropic_api_key: str = ""
    digest_time: str = "07:30"
    timezone: str = "Europe/Kyiv"
    model: str = DEFAULT_MODEL
    effort: str = "low"
    about_me: str = ""
    auto_read_groups: bool = True
    auto_read_channels: bool = True
    auto_read_bots: bool = True
    include_archived: bool = False
    max_chats: int = 200
    messages_per_chat: int = 15
    agent_effort: str = "medium"
    agent_daily_limit_usd: float = 3.0
    # Необов'язково: запис одного вибраного чату в теку SharePoint (див. chatlog.py)
    export_chat: str = ""
    ms_tenant_id: str = ""
    ms_client_id: str = ""
    ms_client_secret: str = ""
    sharepoint_site: str = ""
    sharepoint_folder: str = ""

    @property
    def telegram_ready(self) -> bool:
        return bool(self.telegram_api_id and self.telegram_api_hash)

    @property
    def export_enabled(self) -> bool:
        """Запис чату ввімкнено, щойно вказано, який чат записувати."""
        return bool(self.export_chat)

    def export_missing(self) -> list[str]:
        """Яких полів бракує для запису чату (порожньо — усе заповнено або запис вимкнено)."""
        if not self.export_enabled:
            return []
        names = ("ms_tenant_id", "ms_client_id", "ms_client_secret", "sharepoint_site", "sharepoint_folder")
        return [n for n in names if not getattr(self, n)]

    def missing(self) -> list[str]:
        """Назви незаповнених обов'язкових полів — для сторінки стану."""
        out = []
        if not self.telegram_api_id:
            out.append("telegram_api_id")
        if not self.telegram_api_hash:
            out.append("telegram_api_hash")
        if not self.bot_token:
            out.append("bot_token")
        if not self.anthropic_api_key:
            out.append("anthropic_api_key")
        return out


def _clamp(value, lo: int, hi: int, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _money(value, lo: float, hi: float, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return max(lo, min(hi, v))


def from_dict(raw: dict) -> Settings:
    d = Settings()
    known = {f.name for f in fields(Settings)}
    raw = {k: v for k, v in (raw or {}).items() if k in known and v is not None}

    api_id = raw.get("telegram_api_id")
    try:
        api_id = int(api_id) if api_id not in (None, "", 0) else None
    except (TypeError, ValueError):
        api_id = None

    digest_time = str(raw.get("digest_time", d.digest_time)).strip()
    if not _TIME_RE.match(digest_time):
        digest_time = d.digest_time

    effort = str(raw.get("effort", d.effort)).strip().lower()
    if effort not in EFFORTS:
        effort = d.effort
    agent_effort = str(raw.get("agent_effort", d.agent_effort)).strip().lower()
    if agent_effort not in EFFORTS:
        agent_effort = d.agent_effort

    def text(name: str, default: str = "") -> str:
        return str(raw.get(name, default) or "").strip()

    def flag(name: str) -> bool:
        return bool(raw.get(name, getattr(d, name)))

    return Settings(
        telegram_api_id=api_id,
        telegram_api_hash=text("telegram_api_hash"),
        bot_token=text("bot_token"),
        anthropic_api_key=text("anthropic_api_key"),
        digest_time=digest_time,
        timezone=text("timezone", d.timezone) or d.timezone,
        model=text("model", d.model) or d.model,
        effort=effort,
        about_me=text("about_me"),
        auto_read_groups=flag("auto_read_groups"),
        auto_read_channels=flag("auto_read_channels"),
        auto_read_bots=flag("auto_read_bots"),
        include_archived=flag("include_archived"),
        max_chats=_clamp(raw.get("max_chats"), 10, 500, d.max_chats),
        messages_per_chat=_clamp(raw.get("messages_per_chat"), 3, 50, d.messages_per_chat),
        agent_effort=agent_effort,
        agent_daily_limit_usd=_money(raw.get("agent_daily_limit_usd"), 0.0, 100.0, d.agent_daily_limit_usd),
        export_chat=text("export_chat"),
        ms_tenant_id=text("ms_tenant_id"),
        ms_client_id=text("ms_client_id"),
        ms_client_secret=text("ms_client_secret"),
        sharepoint_site=text("sharepoint_site").rstrip("/"),
        sharepoint_folder=text("sharepoint_folder").strip("/"),
    )


def load(path: Path | None = None) -> Settings:
    p = path or DATA_DIR / "options.json"
    try:
        raw = json.loads(p.read_text("utf-8"))
    except FileNotFoundError:
        raw = {}
    return from_dict(raw)
