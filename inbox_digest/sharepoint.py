"""Мінімальний клієнт Microsoft Graph: прочитати й записати текстовий файл у теці SharePoint.

Вхід — від імені застосунку Entra (client credentials). Найменший достатній дозвіл —
Sites.Selected з роллю write лише на потрібний сайт: інших сайтів і пошти застосунок не бачить.
Секрет застосунку живе лише в налаштуваннях програми й ніколи не пишеться в журнал.
"""
from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import quote, urlsplit

import aiohttp

GRAPH = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
LIBRARY_PREFIXES = ("Shared Documents/", "Documents/", "Документи/", "Спільні документи/")


class SharePointError(Exception):
    """Помилка з поясненням українською — для сторінки програми й /status."""


def site_ref(site_url: str) -> str:
    """https://host/sites/Name → host:/sites/Name — так Graph шукає сайт за адресою."""
    parts = urlsplit(site_url if "://" in site_url else "https://" + site_url)
    if not parts.netloc or not parts.path.strip("/"):
        raise SharePointError("sharepoint_site має бути адресою сайту, наприклад https://…sharepoint.com/sites/Назва")
    return f"{parts.netloc}:{quote(parts.path.rstrip('/'))}"


def clean_folder(folder: str) -> str:
    """Шлях теки всередині бібліотеки «Документи» сайту, без назви самої бібліотеки."""
    folder = folder.strip().strip("/")
    for prefix in LIBRARY_PREFIXES:
        if folder.startswith(prefix):
            folder = folder[len(prefix):]
            break
    return folder


class SharePoint:
    def __init__(self, http: aiohttp.ClientSession, tenant: str, client_id: str, secret: str, site_url: str):
        self._http = http
        self._tenant = tenant
        self._client_id = client_id
        self._secret = secret
        self._site_url = site_url
        self._token = ""
        self._token_until = 0.0
        self._site_id = ""

    async def _get_token(self) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        data = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._secret,
            "scope": "https://graph.microsoft.com/.default",
        }
        try:
            async with self._http.post(TOKEN_URL.format(tenant=quote(self._tenant)), data=data,
                                       timeout=aiohttp.ClientTimeout(total=30)) as r:
                body = await r.json(content_type=None)
                status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            raise SharePointError(f"Немає зв'язку з Microsoft: {type(e).__name__}") from None
        if status != 200 or not isinstance(body, dict) or "access_token" not in body:
            raise SharePointError("Microsoft не прийняв ms_tenant_id / ms_client_id / ms_client_secret "
                                  "(перевірте їх і чи не сплив термін секрету).")
        self._token = body["access_token"]
        self._token_until = time.monotonic() + max(60, int(body.get("expires_in", 3600)) - 300)
        return self._token

    async def _request(self, method: str, url: str, data: bytes | None = None) -> tuple[int, bytes]:
        for attempt in range(3):
            headers = {"Authorization": f"Bearer {await self._get_token()}"}
            if data is not None:
                headers["Content-Type"] = "text/markdown; charset=utf-8"
            try:
                async with self._http.request(method, url, data=data, headers=headers,
                                              timeout=aiohttp.ClientTimeout(total=120)) as r:
                    body = await r.read()
                    status = r.status
                    retry_after = r.headers.get("Retry-After", "")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt == 2:
                    raise SharePointError(f"Немає зв'язку з SharePoint: {type(e).__name__}") from None
                await asyncio.sleep(5)
                continue
            if status == 401 and attempt == 0:
                self._token = ""  # токен міг застаріти — один раз беремо новий
                continue
            if status in (429, 503) and attempt < 2:
                await asyncio.sleep(min(60, int(retry_after) if retry_after.isdigit() else 10))
                continue
            return status, body
        return status, body

    async def _site(self) -> str:
        if self._site_id:
            return self._site_id
        status, body = await self._request("GET", f"{GRAPH}/sites/{site_ref(self._site_url)}?$select=id")
        if status in (401, 403):
            raise SharePointError("Застосунок не має доступу до сайту: потрібен дозвіл Sites.Selected "
                                  "і роль write саме на цей сайт.")
        if status == 404:
            raise SharePointError("Сайт не знайдено — перевірте sharepoint_site.")
        if status != 200:
            raise SharePointError(f"SharePoint відповів {status} на запит сайту.")
        self._site_id = json.loads(body)["id"]
        return self._site_id

    def _item_url(self, site_id: str, path: str) -> str:
        return f"{GRAPH}/sites/{site_id}/drive/root:/{quote(path)}:/content"

    async def download(self, path: str) -> bytes | None:
        """Вміст файлу або None, якщо його ще немає."""
        status, body = await self._request("GET", self._item_url(await self._site(), path))
        if status == 404:
            return None
        if status in (401, 403):
            raise SharePointError("Немає права читати теку на сайті — перевірте роль write для застосунку.")
        if status != 200:
            raise SharePointError(f"SharePoint відповів {status} на читання файлу.")
        return body

    async def upload(self, path: str, data: bytes) -> None:
        """Створює або замінює файл (до 4 МБ); відсутні теки SharePoint створює сам."""
        status, _ = await self._request("PUT", self._item_url(await self._site(), path), data)
        if status in (401, 403):
            raise SharePointError("Немає права писати на сайт — потрібна роль write для застосунку.")
        if status == 423:
            raise SharePointError("Файл заблоковано (відкритий на редагування) — спробую пізніше.")
        if status not in (200, 201):
            raise SharePointError(f"SharePoint відповів {status} на запис файлу.")
