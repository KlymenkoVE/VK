# Особисте

Особисті програми для домашнього Home Assistant. Тут нічого робочого: робочий код компаній — у репозиторії HEADWORK.

| Програма | Що робить |
|---|---|
| [`inbox_digest`](inbox_digest/DOCS.md) — Ранковий розбір | Щоранку розбирає непрочитане в Telegram: важливе — вам, шум позначає прочитаним |

## Як підключити до Home Assistant

Репозиторій приватний, тому Home Assistant потрібен ключ лише на читання:

1. GitHub → Settings → Developer settings → Fine-grained tokens → *Generate new token*.
   - Repository access: *Only select repositories* → `osobyste`.
   - Permissions → Repository → *Contents: Read-only*. Більше нічого.
2. Home Assistant → Налаштування → Програми → Магазин → ⋮ → Репозиторії → додати адресу:
   `https://<токен>@github.com/KlymenkoVE/osobyste`
3. У магазині з'явиться «Ранковий розбір» → Встановити. Далі — інструкція у вкладці «Документація» програми.

Ключі й паролі в цей репозиторій не кладемо: вони живуть лише в налаштуваннях програми на Home Assistant.

## Тести

```bash
pip install -r inbox_digest/requirements.txt pytest pytest-asyncio pytest-aiohttp
python -m pytest -q inbox_digest/tests
```
