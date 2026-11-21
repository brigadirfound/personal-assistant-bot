"""python -m bot — работа, python -m bot check — проверка токена, шлюза и моделей."""
from __future__ import annotations

import asyncio
import logging
import sys

from . import __version__, seed
from .app import App
from .clock import Clock, get_tz
from .config import Config, ConfigError, load_config
from .llm import LLM, LLMError
from .store import Store
from .stt import STT
from .telegram import Telegram, TelegramError


def make_llm(cfg: Config) -> LLM:
    backup = LLM(cfg.llm_backup_base_url, cfg.llm_backup_api_key, list(cfg.llm_backup_models), "chat", cfg.llm_timeout)
    return LLM(cfg.llm_base_url, cfg.llm_api_key, [cfg.llm_model, cfg.llm_fallback_model], cfg.llm_api,
               cfg.llm_timeout, backup=backup)


def make_stt(cfg: Config) -> STT:
    return STT(cfg.stt_base_url, cfg.stt_api_key, cfg.stt_model)


def check_stt(cfg: Config) -> bool:
    if not cfg.stt_api_key:
        print("Голосовые: ключ не задан (STT_API_KEY) — бот попросит писать текстом")
        return True
    try:
        models = LLM(cfg.stt_base_url, cfg.stt_api_key, ["-"]).models_list()
    except (LLMError, ValueError) as exc:
        print(f"Голосовые: сервис не принял ключ — {exc}")
        return False
    if cfg.stt_model not in models:
        print(f"Голосовые: модели {cfg.stt_model} нет у сервиса. Есть: {', '.join(m for m in models if 'whisper' in m)}")
        return False
    print(f"Голосовые: ок, {cfg.stt_model}")
    return True


def check(cfg: Config) -> int:
    ok = True
    print(f"Личный Ассистент {__version__}")
    print(f"Владелец: {cfg.owner_id} · часовой пояс: {cfg.tz_name} · данные: {cfg.data_dir}")
    try:
        me = Telegram(cfg.token, cfg.telegram_proxy).call("getMe", timeout=15)
        print(f"Telegram: ок, бот @{me.get('username')}")
    except TelegramError as exc:
        ok = False
        print(f"Telegram: ошибка — {exc}")
    ok = check_stt(cfg) and ok
    llm = make_llm(cfg)
    if not (cfg.llm_base_url and cfg.llm_api_key):
        print("Нейросеть: не настроена (LLM_BASE_URL, LLM_API_KEY, LLM_MODEL) — бот работает на кнопках")
        return 0 if ok else 1
    try:
        models = llm.models_list()
        print(f"Шлюз: ок, моделей {len(models)}: {', '.join(models[:60])}")
        for name in (cfg.llm_model, cfg.llm_fallback_model):
            if name and models and name not in models:
                print(f"  ⚠ модели {name} нет в списке шлюза")
    except (LLMError, ValueError) as exc:
        print(f"Шлюз: список моделей не отдал — {exc}")
    if not cfg.llm_model:
        print("Впиши LLM_MODEL: быструю модель из списка выше, а в LLM_FALLBACK_MODEL — запасную")
        return 1
    for model in filter(None, (cfg.llm_model, cfg.llm_fallback_model)):
        try:
            reply = llm.chat("Отвечай одним словом.", [{"role": "user", "content": "Скажи: работает"}],
                             timeout=60, models=[model])
            print(f"Модель {model}: ок за {reply.seconds:.1f} с — «{reply.text[:40]}»")
        except LLMError as exc:
            ok = False
            print(f"Модель {model}: ошибка — {exc}")
    if cfg.llm_api == "chat":
        try:
            native = llm.supports_tools()
            print("Инструменты через tools: " + ("работают" if native else "не работают, бот возьмёт JSON"))
        except LLMError as exc:
            print(f"Инструменты: проверка не прошла — {exc}")
    return 0 if ok else 1


def run(cfg: Config) -> int:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(cfg.data_dir / "assistant.sqlite3", Clock(get_tz(cfg.tz_name)))
    if not store.setting("seeded"):
        store.seed(seed.PROJECTS, seed.MEMORIES, seed.TASKS)
    app = App(store, Telegram(cfg.token, cfg.telegram_proxy), make_llm(cfg), owner_id=cfg.owner_id,
              data_dir=cfg.data_dir, tools_mode=cfg.llm_tools, stt=make_stt(cfg))
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv else "run"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"Настройки: {exc}", file=sys.stderr)
        return 2
    if command == "check":
        return check(cfg)
    if command == "run":
        return run(cfg)
    print("Команды: run, check", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
