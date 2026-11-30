"""Невеликі JSON-файли в /data програми.

Тексти повідомлень сюди НЕ пишуться: лише id чатів, назви, категорії й налаштування.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class JsonStore:
    def __init__(self, path: Path, default: dict):
        self.path = path
        self._default = default
        self.data = self._load()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return json.loads(json.dumps(self._default))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


class Prefs(JsonStore):
    """Налаштування важливості чатів: chat_id → important | noise."""

    LEVELS = ("", "important", "noise")

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "prefs.json", {"chats": {}})

    def get(self, chat_id: int) -> str:
        return self.data["chats"].get(str(chat_id), {}).get("level", "")

    def cycle(self, chat_id: int, title: str) -> str:
        cur = self.get(chat_id)
        nxt = self.LEVELS[(self.LEVELS.index(cur) + 1) % len(self.LEVELS)] if cur in self.LEVELS else ""
        if nxt:
            self.data["chats"][str(chat_id)] = {"level": nxt, "title": title}
        else:
            self.data["chats"].pop(str(chat_id), None)
        self.save()
        return nxt


class State(JsonStore):
    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "state.json", {})
