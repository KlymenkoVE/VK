# Особисте

Особисті програми для домашнього Home Assistant. Тут нічого робочого: робочий код компаній — у репозиторії HEADWORK.

| Програма | Що робить |
|---|---|
| [`inbox_digest`](inbox_digest/DOCS.md) — Ранковий розбір | Щоранку розбирає непрочитане в Telegram: важливе — вам, шум позначає прочитаним |

## Як підключити до Home Assistant

1. Home Assistant → Налаштування → Програми → Магазин → ⋮ → Репозиторії → додати адресу:
   `https://github.com/KlymenkoVE/osobyste`
2. У магазині з'явиться «Ранковий розбір» → Встановити. Далі — інструкція у вкладці «Документація» програми.

Репозиторій відкритий: тут лише код. Ключі, паролі, сеанс Telegram і тексти повідомлень сюди не потрапляють — вони живуть лише в налаштуваннях і теці програми на Home Assistant.

## Тести

```bash
pip install -r inbox_digest/requirements.txt pytest pytest-asyncio pytest-aiohttp
python -m pytest -q inbox_digest/tests
```
