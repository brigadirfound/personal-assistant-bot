"""Подставные часы, Telegram и нейросеть для тестов."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from bot.clock import Clock, get_tz
from bot.llm import LLMError, Reply, ToolCall

OWNER = 178_000_001


class FakeClock(Clock):
    def __init__(self, local: str = "2026-10-04 14:00"):
        super().__init__(get_tz("Europe/Moscow"), now_fn=lambda: self.current)
        self.set(local)

    def set(self, local: str) -> None:
        self.current = datetime.strptime(local, "%Y-%m-%d %H:%M").replace(tzinfo=self.tz).astimezone(timezone.utc)

    def advance(self, **delta) -> None:
        self.current += timedelta(**delta)


class FakeTelegram:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 1000
        self.fail_with: Exception | None = None

    def call(self, method, params=None, timeout=30):
        params = params or {}
        self.calls.append((method, params))
        if self.fail_with is not None and method in ("sendMessage", "editMessageText"):
            raise self.fail_with
        if method == "sendMessage":
            self.next_id += 1
            return {"message_id": self.next_id}
        if method == "getMe":
            return {"username": "my_assistant_bot"}
        if method == "getUpdates":
            return []
        if method == "getFile":
            return {"file_id": params["file_id"], "file_path": f"voice/{params['file_id']}.oga"}
        return True

    def download(self, file_path, timeout=60):
        self.calls.append(("download", {"file_path": file_path}))
        return b"OggS-fake-voice"

    def sent(self) -> list[dict]:
        return [p for m, p in self.calls if m == "sendMessage"]

    def texts(self) -> list[str]:
        return [p["text"] for p in self.sent()]

    def edits(self) -> list[dict]:
        return [p for m, p in self.calls if m == "editMessageText"]


class FakeLLM:
    def __init__(self, replies=(), enabled: bool = True):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    def chat(self, system, messages, tools=None, timeout=None, models=None):
        self.requests.append({"system": system, "messages": [dict(m) for m in messages], "tools": tools})
        if not self.replies:
            raise LLMError("нет заготовленного ответа")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def supports_tools(self) -> bool:
        return True


class FakeSTT:
    def __init__(self, result="", enabled: bool = True):
        self.result = result
        self.enabled = enabled
        self.calls: list[tuple[bytes, str, str]] = []

    def transcribe(self, data, filename="voice.ogg", mime="audio/ogg"):
        self.calls.append((data, filename, mime))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def voice(file_id: str = "v1", duration: int = 5, user: int = OWNER) -> dict:
    return {"update_id": 3, "message": {"message_id": 3, "from": {"id": user}, "chat": {"id": user, "type": "private"},
                                        "voice": {"file_id": file_id, "duration": duration, "mime_type": "audio/ogg",
                                                  "file_size": 9000}}}


def text(value: str) -> Reply:
    return Reply(text=value)


def tools(*calls, say: str = "") -> Reply:
    tool_calls = [ToolCall(f"call{i}", name, args) for i, (name, args) in enumerate(calls)]
    raw = {"content": say, "tool_calls": [
        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.args)}}
        for c in tool_calls]}
    return Reply(text=say, tool_calls=tool_calls, raw=raw)


def message(value: str, user: int = OWNER) -> dict:
    return {"update_id": 1, "message": {"message_id": 1, "from": {"id": user},
                                        "chat": {"id": user, "type": "private"}, "text": value}}


def press(data: str, message_id: int = 555, user: int = OWNER) -> dict:
    return {"update_id": 2, "callback_query": {"id": "cb", "from": {"id": user}, "data": data,
                                               "message": {"message_id": message_id}}}
