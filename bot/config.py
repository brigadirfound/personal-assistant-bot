"""Настройки: переменные окружения, а для пустых — файл .env (путь можно задать в ENV_FILE)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    pass


def read_env_file(path: str | Path) -> dict[str, str]:
    values = {}
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key] = value
    return values


@dataclass(frozen=True)
class Config:
    token: str
    owner_id: int
    tz_name: str
    data_dir: Path
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_fallback_model: str
    llm_api: str
    llm_tools: str
    llm_timeout: float
    telegram_proxy: str
    stt_base_url: str = ""
    stt_api_key: str = ""
    stt_model: str = ""
    # Запасной провайдер нейросети: если основной шлюз не отвечает ни одной моделью.
    llm_backup_base_url: str = ""
    llm_backup_api_key: str = ""
    llm_backup_models: tuple[str, ...] = ()


def load_config(environ: dict | None = None, env_file: str | Path | None = None) -> Config:
    environ = os.environ if environ is None else environ
    values: dict[str, str] = {}
    path = Path(env_file or environ.get("ENV_FILE") or ".env")
    if path.is_file():
        values.update(read_env_file(path))
    values.update({k: v for k, v in environ.items() if v.strip()})

    token = values.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", token):
        raise ConfigError("TELEGRAM_BOT_TOKEN пустой или не похож на токен из @BotFather")
    owner = values.get("OWNER_ID", "").strip()
    if not owner.isdigit():
        raise ConfigError("OWNER_ID — твой числовой Telegram ID: без него бот не знает, кого слушаться")
    api = values.get("LLM_API", "chat").strip().lower()
    if api not in ("chat", "responses"):
        raise ConfigError("LLM_API: chat или responses")
    tools = values.get("LLM_TOOLS", "auto").strip().lower()
    if tools not in ("auto", "native", "json"):
        raise ConfigError("LLM_TOOLS: auto, native или json")
    try:
        timeout = float(values.get("LLM_TIMEOUT", "75"))
    except ValueError:
        raise ConfigError("LLM_TIMEOUT — число секунд") from None
    return Config(
        token=token,
        owner_id=int(owner),
        tz_name=values.get("TZ_NAME", "Europe/Moscow").strip(),
        data_dir=Path(values.get("DATA_DIR", "data").strip()),
        llm_base_url=values.get("LLM_BASE_URL", "").strip().rstrip("/"),
        llm_api_key=values.get("LLM_API_KEY", "").strip(),
        llm_model=values.get("LLM_MODEL", "").strip(),
        llm_fallback_model=values.get("LLM_FALLBACK_MODEL", "").strip(),
        llm_api=api,
        llm_tools=tools,
        llm_timeout=timeout,
        telegram_proxy=values.get("TELEGRAM_PROXY", "").strip(),
        stt_base_url=values.get("STT_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/"),
        stt_api_key=values.get("STT_API_KEY", "").strip(),
        stt_model=values.get("STT_MODEL", "whisper-large-v3-turbo").strip(),
        llm_backup_base_url=values.get("LLM_BACKUP_BASE_URL", "").strip().rstrip("/"),
        llm_backup_api_key=values.get("LLM_BACKUP_API_KEY", "").strip(),
        llm_backup_models=tuple(m.strip() for m in values.get("LLM_BACKUP_MODELS", "").split(",") if m.strip()),
    )
