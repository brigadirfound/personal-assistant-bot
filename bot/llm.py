"""Нейросеть через OpenAI-совместимый шлюз.

Инструменты вызываются одним из двух способов:
- native — поле tools в /chat/completions, если шлюз его поддерживает;
- json — модель отвечает JSON-объектом с действиями; работает с любым шлюзом.
Какой способ работает, бот проверяет сам (Agent.detect_mode).
"""
from __future__ import annotations

import http.client
import json
import re
import time
from dataclasses import dataclass, field

from . import net


class LLMError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: dict | None = None
    model: str = ""
    seconds: float = 0.0


def _error_text(raw: bytes) -> str:
    try:
        data = json.loads(raw)
        error = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(error, dict):
            return str(error.get("message") or error.get("msg") or error)[:300]
        return str(error)[:300]
    except ValueError:
        return raw[:300].decode("utf-8", "replace")


class LLM:
    # Шлюз отвечает 429 «Concurrency limit exceeded», когда ключом пользуются одновременно
    # и 503 «No available accounts» при перегрузке. Оба проходят сами: один повтор после паузы.
    RETRY_STATUSES = (429, 503)
    retry_pause = 4.0
    # Когда основной шлюз лёг, а запасной ответил, бот полчаса ходит сразу к запасному, а потом снова пробует основной.
    backup_hold = 1800.0

    def __init__(self, base_url: str, api_key: str, models: list[str], api: str = "chat",
                 timeout: float = 90, transport=net.request, backup: "LLM | None" = None):
        self.base = (base_url or "").rstrip("/")
        self.key = api_key or ""
        self.models = [m for m in models if m]
        self.api = api
        self.timeout = timeout
        self._transport = transport
        self.backup = backup if backup is not None and backup.enabled else None
        self._backup_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.base and self.key and self.models)

    def _post(self, path: str, payload: dict, timeout: float) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"}
        try:
            status, raw = self._transport(self.base + path, body, headers, timeout, None)
        except (OSError, http.client.HTTPException) as exc:
            raise LLMError(f"сеть: {type(exc).__name__}") from None
        if status >= 400:
            raise LLMError(f"{status} {_error_text(raw)}", status)
        try:
            return json.loads(raw)
        except ValueError:
            raise LLMError("ответ не JSON") from None

    def models_list(self, timeout: float = 20) -> list[str]:
        try:
            status, raw = self._transport(self.base + "/models", None, {"Authorization": f"Bearer {self.key}"},
                                          timeout, None)
        except (OSError, http.client.HTTPException) as exc:
            raise LLMError(f"сеть: {type(exc).__name__}") from None
        if status >= 400:
            raise LLMError(f"{status} {_error_text(raw)}")
        data = json.loads(raw)
        return sorted(str(m.get("id")) for m in data.get("data", []) if isinstance(m, dict))

    def chat(self, system: str, messages: list[dict], tools: list[dict] | None = None,
             timeout: float | None = None, models: list[str] | None = None) -> Reply:
        """Ответ основной модели, при сбое — запасной, а если лёг весь шлюз — запасного провайдера (backup).
        Явный список models проверяет только основной шлюз (python -m bot check)."""
        if self.backup is None or models is not None:
            return self._chat_here(system, messages, tools, timeout, models)
        if time.monotonic() < self._backup_until:
            try:
                return self.backup.chat(system, messages, tools, timeout)
            except LLMError:
                pass  # запасной тоже не ответил: пробуем основной
        try:
            return self._chat_here(system, messages, tools, timeout, None)
        except LLMError:
            reply = self.backup.chat(system, messages, tools, timeout)
            self._backup_until = time.monotonic() + self.backup_hold
            return reply

    def _chat_here(self, system, messages, tools, timeout, models) -> Reply:
        last: LLMError | None = None
        for model in models or self.models:
            for attempt in range(2):
                started = time.monotonic()
                try:
                    if self.api == "responses":
                        reply = self._responses(model, system, messages, timeout)
                    else:
                        reply = self._chat(model, system, messages, tools, timeout)
                except LLMError as exc:
                    last = exc
                    if attempt == 0 and exc.status in self.RETRY_STATUSES:
                        time.sleep(self.retry_pause)
                        continue
                    break
                reply.model = model
                reply.seconds = time.monotonic() - started
                return reply
        raise last or LLMError("модель не задана")

    def _chat(self, model, system, messages, tools, timeout) -> Reply:
        payload = {"model": model, "messages": [{"role": "system", "content": system}, *messages]}
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        data = self._post("/chat/completions", payload, timeout or self.timeout)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError("в ответе нет сообщения") from None
        calls = []
        for i, call in enumerate(message.get("tool_calls") or []):
            function = call.get("function") or {}
            try:
                args = json.loads(function.get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append(ToolCall(call.get("id") or f"call_{i}", function.get("name", ""),
                                  args if isinstance(args, dict) else {}))
        text = message.get("content") or ""
        if isinstance(text, list):
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        return Reply(text=text.strip(), tool_calls=calls, raw=message)

    @staticmethod
    def _response_content(content):
        """Картинки и текст в виде частей Responses API."""
        if not isinstance(content, list):
            return content
        parts = []
        for part in content:
            if part.get("type") == "text":
                parts.append({"type": "input_text", "text": part.get("text", "")})
            elif part.get("type") == "image_url":
                parts.append({"type": "input_image", "image_url": (part.get("image_url") or {}).get("url", "")})
        return parts

    def _responses(self, model, system, messages, timeout) -> Reply:
        items = [{"role": m["role"] if m["role"] in ("user", "assistant") else "user",
                  "content": self._response_content(m["content"])} for m in messages]
        data = self._post("/responses", {"model": model, "instructions": system, "input": items},
                          timeout or self.timeout)
        text = data.get("output_text") or ""
        if not text:
            parts = []
            for item in data.get("output") or []:
                if isinstance(item, dict) and item.get("type") == "message":
                    for piece in item.get("content") or []:
                        if piece.get("type") in ("output_text", "text"):
                            parts.append(piece.get("text", ""))
            text = "".join(parts)
        if not text.strip():
            raise LLMError("пустой ответ")
        return Reply(text=text.strip())

    def supports_tools(self) -> bool:
        """Проверка: вызовет ли модель инструмент через поле tools."""
        if self.api != "chat":
            return False
        ping = {"name": "ping", "description": "Проверка связи.",
                "parameters": {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"]}}
        reply = self.chat("Ты проверяешь вызов инструментов. Вызови инструмент ping.",
                          [{"role": "user", "content": "Вызови ping с word=pong."}], tools=[ping], timeout=40)
        return any(call.name == "ping" for call in reply.tool_calls)


def extract_json(text: str) -> dict | None:
    """Первый JSON-объект из ответа модели: терпит ```-обёртки и текст вокруг."""
    cleaned = re.sub(r"^\s*```(?:json)?|```\s*$", "", text.strip())
    start = cleaned.find("{")
    if start < 0:
        return None
    depth, in_string, escaped = 0, False, False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(cleaned[start:i + 1])
                except ValueError:
                    return None
                return value if isinstance(value, dict) else None
    return None
