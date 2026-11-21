"""Telegram Bot API. В ошибках никогда нет адреса запроса: в нём токен бота."""
from __future__ import annotations

import http.client
import json

from . import net


class TelegramError(Exception):
    def __init__(self, code: int, description: str = "", retry_after: int | None = None):
        super().__init__(f"Telegram {code}: {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after

    @property
    def temporary(self) -> bool:
        """Сеть, перегрузка или сбой у Telegram: стоит повторить позже."""
        return self.code == 0 or self.code == 429 or self.code >= 500


class Telegram:
    def __init__(self, token: str, proxy: str = "", transport=net.request):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._files = f"https://api.telegram.org/file/bot{token}/"
        self._proxy = proxy or None
        self._transport = transport

    def download(self, file_path: str, timeout: float = 60) -> bytes:
        """Файл по file_path из getFile. Боту Telegram отдаёт файлы до 20 МБ."""
        try:
            status, raw = self._transport(self._files + file_path, None, {}, timeout, self._proxy)
        except (OSError, http.client.HTTPException) as exc:
            raise TelegramError(0, f"сеть: {type(exc).__name__}") from None
        if status != 200:
            raise TelegramError(status, "файл не скачался")
        return raw

    def call(self, method: str, params: dict | None = None, timeout: float = 30):
        body = json.dumps(params or {}, ensure_ascii=False).encode("utf-8")
        try:
            status, raw = self._transport(self._base + method, body, {"Content-Type": "application/json"},
                                          timeout, self._proxy)
        except (OSError, http.client.HTTPException) as exc:
            raise TelegramError(0, f"сеть: {type(exc).__name__}") from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise TelegramError(status, "ответ не JSON") from None
        if not data.get("ok"):
            extra = data.get("parameters") or {}
            raise TelegramError(int(data.get("error_code") or status), str(data.get("description") or ""),
                                extra.get("retry_after"))
        return data["result"]
