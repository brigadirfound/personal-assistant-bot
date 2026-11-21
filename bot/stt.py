"""Голосовые в текст через OpenAI-совместимый /audio/transcriptions. По умолчанию Groq, Whisper large v3 turbo.

Telegram присылает голосовые в OGG/Opus — Groq принимает их как есть, перекодировать не нужно.
"""
from __future__ import annotations

import http.client
import json
import uuid

from . import net
from .llm import _error_text


class STTError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class STT:
    def __init__(self, base_url: str, api_key: str, model: str, language: str = "ru", timeout: float = 90,
                 transport=net.request):
        self.base = (base_url or "").rstrip("/")
        self.key = api_key or ""
        self.model = model
        self.language = language
        self.timeout = timeout
        self._transport = transport

    @property
    def enabled(self) -> bool:
        return bool(self.base and self.key and self.model)

    def transcribe(self, data: bytes, filename: str = "voice.ogg", mime: str = "audio/ogg") -> str:
        boundary = uuid.uuid4().hex
        fields = {"model": self.model, "language": self.language, "response_format": "json", "temperature": "0"}
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
                 for name, value in fields.items()]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                     f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": f"multipart/form-data; boundary={boundary}"}
        try:
            status, raw = self._transport(self.base + "/audio/transcriptions", b"".join(parts), headers,
                                          self.timeout, None)
        except (OSError, http.client.HTTPException) as exc:
            raise STTError(f"сеть: {type(exc).__name__}") from None
        if status >= 400:
            raise STTError(f"{status} {_error_text(raw)}", status)
        try:
            return str(json.loads(raw).get("text") or "").strip()
        except (ValueError, AttributeError):
            raise STTError("ответ не JSON") from None
