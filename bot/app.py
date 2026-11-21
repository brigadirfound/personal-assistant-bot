"""Бот целиком: сообщения, голосовые, картинки, кнопки и расписание — напоминания, карточка дня, дневник."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import signal
import time as systime
from datetime import date, time, timedelta
from pathlib import Path

from . import __version__, daily, quickparse, ru, seed, views
from .agent import Agent, Outcome
from .clock import iso, parse_iso, parse_time
from .llm import LLM, LLMError
from .store import KEEP, Store
from .stt import STT, STTError
from .telegram import TelegramError
from .views import btn, h

log = logging.getLogger("assistant")

MENU = {"keyboard": [[{"text": "📋 Сегодня"}, {"text": "🧭 Что сейчас?"}, {"text": "📂 Все задачи"}]],
        "resize_keyboard": True, "is_persistent": True}

COMMANDS = [("today", "Дела на сегодня"), ("now", "Что сделать прямо сейчас"), ("tasks", "Все задачи"), ("sos", "Тяжело: что делать"),
            ("memory", "Что я о тебе помню"), ("settings", "Время утреннего сообщения"), ("help", "Что я умею")]

PRAISE = ["Есть! 💪", "Закрыто 🔥", "Минус одна 👊", "Так держать!", "Красава, дальше!"]

# Утренний список после этого часа уже не нужен: день прошёл.
PLAN_DEADLINE = time(18, 0)
TICK_SECONDS = 20
VOICE_MAX_SECONDS = 600
DIARY_WINDOW = timedelta(hours=4)  # бот был выключен в момент вопроса — спросит позже, но не дольше этого

class App:
    def __init__(self, store: Store, tg, llm: LLM, *, owner_id: int, data_dir: Path, tools_mode: str = "auto",
                 stt: STT | None = None):
        self.store = store
        self.clock = store.clock
        self.tg = tg
        self.llm = llm
        self.stt = stt or STT("", "", "")
        self.owner = owner_id
        self.data_dir = Path(data_dir)
        self.agent = Agent(store, llm, tools_mode)
        self.chat_lock = asyncio.Lock()
        self.started = int(systime.time())
        self.telegram_ok: bool | None = None
        self.stopping = False
        self._busy: set[str] = set()
        self._lines: dict[tuple[str, str], str] = {}
        self._background: set[asyncio.Task] = set()
        self._ignored: set = set()

    # --- Telegram ------------------------------------------------------------

    async def call(self, method: str, params: dict | None = None, timeout: float = 30):
        return await asyncio.to_thread(self.tg.call, method, params, timeout)

    async def _deliver(self, method: str, params: dict):
        for attempt in range(3):
            try:
                return await self.call(method, params)
            except TelegramError as exc:
                if "can't parse entities" in exc.description and params.get("parse_mode"):
                    params = {k: v for k, v in params.items() if k != "parse_mode"}
                    params["text"] = views.strip_tags(params["text"])
                    continue
                if exc.code == 429 and attempt < 2:
                    await asyncio.sleep(min(exc.retry_after or 3, 30))
                    continue
                raise
        return None

    async def send(self, text: str, markup: dict | None = None) -> int | None:
        """Сообщение владельцу. Длинное режется на части, клавиатура — у последней."""
        chunks = views.split_message(text)
        message_id = None
        for i, chunk in enumerate(chunks):
            params = {"chat_id": self.owner, "text": chunk, "parse_mode": "HTML",
                      "link_preview_options": {"is_disabled": True}}
            if markup is not None and i == len(chunks) - 1:
                params["reply_markup"] = markup
            result = await self._deliver("sendMessage", params)
            message_id = result.get("message_id") if isinstance(result, dict) else None
        return message_id

    async def edit(self, message_id: int | None, text: str, markup: dict | None = None) -> None:
        """Правит сообщение с кнопками. Без markup клавиатура исчезает."""
        if message_id is None:
            await self.send(text, markup)
            return
        params = {"chat_id": self.owner, "message_id": message_id, "text": views.split_message(text)[0],
                  "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if markup is not None:
            params["reply_markup"] = markup
        try:
            await self._deliver("editMessageText", params)
        except TelegramError as exc:
            if "message is not modified" in exc.description:
                return
            if "message to edit not found" in exc.description or "can't be edited" in exc.description:
                await self.send(text, markup)
                return
            raise

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        try:
            await self.call("answerCallbackQuery", params)
        except TelegramError:
            pass

    async def safe_send(self, text: str) -> None:
        try:
            await self.send(text)
        except TelegramError as exc:
            log.warning("не смог отправить сообщение: %s", exc)

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # --- входящие ------------------------------------------------------------

    def is_owner(self, user: dict | None, chat: dict | None = None) -> bool:
        user_id = (user or {}).get("id")
        if user_id == self.owner and (chat is None or chat.get("type") == "private"):
            return True
        if user_id not in self._ignored:
            self._ignored.add(user_id)
            log.info("сообщение не от владельца (%s) пропущено", user_id)
        return False

    async def handle_update(self, update: dict) -> None:
        changes = self.store.db.total_changes
        try:
            if "callback_query" in update:
                await self.on_callback(update["callback_query"])
            elif "message" in update:
                await self.on_message(update["message"])
        except Exception:
            log.exception("сбой при обработке обновления")
            await self.safe_send("⚠️ На этом сообщении что-то сломалось. Ошибку я записал в журнал.")
        if self.store.db.total_changes != changes:
            await self.refresh_card()

    async def on_message(self, message: dict) -> None:
        if not self.is_owner(message.get("from"), message.get("chat")):
            return
        text = (message.get("text") or "").strip()
        image = self._image_of(message)
        if image:
            await self.on_photo(message, image, (message.get("caption") or "").strip())
            return
        if not text:
            if message.get("voice") or message.get("audio") or message.get("video_note"):
                await self.on_voice(message)
            else:
                await self.send("Понимаю текст, голосовые и картинки, а другие файлы пока нет.")
            return
        if text.startswith("/"):
            command, _, rest = text[1:].partition(" ")
            command = command.split("@")[0].lower()
            if command == "settings":
                await self.cmd_settings(rest.strip())
                return
            handler = {"start": self.cmd_start, "help": self.cmd_start, "today": self.show_today,
                       "tasks": self.show_all, "memory": self.show_memory, "sos": self.show_sos,
                       "now": self.cmd_now}.get(command)
            if handler is None:
                await self.send("Не знаю такой команды. /help — что я умею.")
            else:
                await handler()
            return
        handler = {"📋 сегодня": self.show_today, "📂 все задачи": self.show_all,
                   "🧭 что сейчас?": self.cmd_now}.get(text.lower())
        if handler:
            await handler()
            return
        await self.on_text(text, reply=self._replied_text(message))

    @staticmethod
    def _replied_text(message: dict) -> str | None:
        """На какое сообщение владелец отвечает: выделенная цитата или всё сообщение целиком."""
        quote = (message.get("quote") or {}).get("text")
        replied = message.get("reply_to_message") or {}
        source = quote or replied.get("text") or replied.get("caption")
        return views.short(source.strip(), 800) if source and source.strip() else None

    @staticmethod
    def _image_of(message: dict) -> tuple[str, str] | None:
        """Фото (берём самый крупный размер) или картинка, присланная файлом: (file_id, mime)."""
        sizes = message.get("photo") or []
        if sizes:
            best = max(sizes, key=lambda s: (s.get("width", 0) * s.get("height", 0), s.get("file_size", 0)))
            return best["file_id"], "image/jpeg"
        document = message.get("document") or {}
        mime = document.get("mime_type") or ""
        if mime in ("image/jpeg", "image/png", "image/webp", "image/gif") and document.get("file_id"):
            return document["file_id"], mime
        return None

    async def on_photo(self, message: dict, image: tuple[str, str], caption: str) -> None:
        """Картинка → нейросеть вместе с подписью и тем, на что владелец отвечает."""
        if not self.llm.enabled:
            await self.send("Картинки понимаю только через нейросеть, а она сейчас не подключена. Опиши словами 🙏")
            return
        file_id, mime = image
        try:
            info = await self.call("getFile", {"file_id": file_id})
            data = await asyncio.to_thread(self.tg.download, info["file_path"])
        except (TelegramError, KeyError) as exc:
            log.warning("картинка не скачалась: %s", exc)
            await self.send("Не смог скачать картинку. Пришли её ещё раз.")
            return
        if len(data) > 8 * 1024 * 1024:
            await self.send("Картинка слишком тяжёлая. Пришли её как фото, а не файлом, — Telegram её сожмёт.")
            return
        url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        await self.on_text(caption or "Посмотри на картинку и подскажи, что с этим делать.",
                           reply=self._replied_text(message), image=url)

    async def on_voice(self, message: dict) -> None:
        """Голосовое → текст через распознавание → дальше как обычное сообщение."""
        media = message.get("voice") or message.get("audio") or message.get("video_note") or {}
        if not self.stt.enabled:
            await self.send("Голосовые заработают, когда в настройках появится ключ Groq. Пока напиши текстом 🙏")
            return
        if (media.get("duration") or 0) > VOICE_MAX_SECONDS or (media.get("file_size") or 0) > 19 * 1024 * 1024:
            await self.send("Голосовое длинновато: разбираю до 10 минут. Разбей на части или напиши текстом.")
            return
        typing = self.spawn(self.keep_typing())
        try:
            info = await self.call("getFile", {"file_id": media["file_id"]})
            data = await asyncio.to_thread(self.tg.download, info["file_path"])
            if message.get("voice"):
                name, mime = "voice.ogg", "audio/ogg"
            elif message.get("video_note"):
                name, mime = "note.mp4", "video/mp4"
            else:
                name = media.get("file_name") or "audio" + Path(info["file_path"]).suffix
                mime = media.get("mime_type") or "audio/mpeg"
            text = await asyncio.to_thread(self.stt.transcribe, data, name, mime)
        except (TelegramError, STTError, KeyError) as exc:
            log.warning("голосовое не разобрано: %s", exc)
            reason = "сервис распознавания занят" if getattr(exc, "status", None) == 429 else "что-то со связью"
            await self.send(f"Не смог разобрать голосовое: {reason}. Повтори чуть позже или напиши текстом.")
            return
        finally:
            typing.cancel()
        if not text:
            await self.send("В голосовом не расслышал слов. Повтори или напиши текстом.")
            return
        await self.send(f"🎙 <i>{h(views.short(text, 700))}</i>")
        await self.on_text(text, reply=self._replied_text(message))

    async def cmd_now(self) -> None:
        if not self.llm.enabled:
            await self.show_today()
            return
        await self.on_text("🧭 Что сейчас?", hint=views.NOW_HINT)

    async def on_text(self, text: str, *, reply: str | None = None, image: str | None = None,
                      hint: str = "") -> None:
        """Свободный текст (и картинка): нейросеть с инструментами, а без неё — быстрый разбор дат."""
        if not self.llm.enabled:
            await self.quick_capture(text, "")
            return
        async with self.chat_lock:
            typing = self.spawn(self.keep_typing())
            try:
                out = await self.agent.respond(text, reply=reply, image=image, hint=hint)
            except Exception:
                log.exception("ассистент упал")
                out = Outcome(failed="внутренняя ошибка")
            finally:
                typing.cancel()
        if not out.failed:
            await self.reply(out)
            return
        log.warning("нейросеть не ответила: %s", out.failed)
        if out.receipts or out.confirm or out.offers:
            out.reply = "Нейросеть отвалилась на середине. Вот что успел сделать:"
            await self.reply(out)
            return
        if image:
            await self.send("⚠️ Нейросеть не ответила вовремя, а без неё картинку не разобрать. "
                            "Пришли её ещё раз чуть позже.")
            return
        # Сообщение не превращаем в задачу молча: пусть владелец решит, повторить или записать.
        pending = self.store.add_pending({"op": "retry", "text": text, "reply": reply})
        await self.send("⚠️ Нейросеть не ответила вовремя: шлюз перегружен. Сообщение не потерялось.",
                        {"inline_keyboard": [[btn("🔁 Повторить", f"rt:{pending}:again")],
                                             [btn("📝 Задачей", f"rt:{pending}:task"),
                                              btn("📓 В дневник", f"rt:{pending}:diary")]]})

    async def keep_typing(self) -> None:
        try:
            while True:
                try:
                    await self.call("sendChatAction", {"chat_id": self.owner, "action": "typing"}, 10)
                except TelegramError:
                    pass
                await asyncio.sleep(4.5)
        except asyncio.CancelledError:
            pass

    async def reply(self, out: Outcome) -> None:
        parts = []
        if out.reply:
            parts.append(views.md_to_html(out.reply))
        if out.receipts:
            parts.append("\n\n".join(out.receipts))
        if parts or not (out.confirm or out.offers):
            await self.send("\n\n".join(parts) or "Ок.")
        for pending_id, question in out.confirm:
            await self.send(question, views.confirm_keyboard(pending_id))
        for pending_id, question in out.offers:
            await self.send(question, views.offer_keyboard(pending_id))

    async def quick_capture(self, text: str, note: str) -> None:
        parsed = quickparse.parse(text, self.clock.local_now())
        task = self.store.add_task(parsed.title, due_date=parsed.date, due_time=parsed.time)
        when = ru.due_text(task.due_date, task.due_time, self.clock.today())
        await self.send(f"{h(note)}Записал: <b>{h(task.title)}</b> — {when}.", views.capture_keyboard(task.id))

    # --- команды и списки ----------------------------------------------------

    async def cmd_start(self) -> None:
        text = views.help_text(self.store.setting("plan_time"), self.store.setting("diary_time"), self.llm.enabled,
                               self.stt.enabled)
        await self.send(text, MENU)

    async def show_today(self) -> None:
        await self.send_card(self.clock.today(), morning=False)

    async def show_all(self) -> None:
        """Хвосты и две недели вперёд по дням; полный список — по кнопке."""
        today = self.clock.today()
        by_day = [(today + timedelta(days=i), self.store.due_on(today + timedelta(days=i))) for i in range(14)]
        horizon = (today + timedelta(days=13)).isoformat()
        later = sum(1 for t in self.store.open_tasks() if t.due_date and t.due_date > horizon)
        await self.send(*views.upcoming_message(today, self.store.overdue(today), by_day, len(self.store.undated()),
                                                later))

    async def show_full(self) -> None:
        tasks = self.store.open_tasks()
        groups = []
        for project in self.store.projects():
            items = [t for t in tasks if t.project_id == project["id"]]
            if items:
                groups.append((f"{project['emoji']} {h(project['name'])}".strip(), items))
        loose = [t for t in tasks if t.project_id is None]
        if loose:
            groups.append(("Без проекта", loose))
        await self.send(views.all_message(groups, self.store.open_tasks("reminder"), self.clock.today()))

    async def show_memory(self) -> None:
        rows = self.store.memories()
        if rows:
            text = "<b>Что я о тебе помню</b>\n\n" + "\n".join(f"{r['id']}. {h(r['text'])}" for r in rows)
        else:
            text = "Пока ничего не помню."
        text += "\n\nЧтобы добавить или убрать, скажи: «запомни: …» или «забудь пункт 3»."
        await self.send(text)

    async def cmd_settings(self, arg: str) -> None:
        match = re.fullmatch(r"(plan|план|diary|дневник)?\s*(\d{1,2})[:.](\d{2})", arg.lower())
        if match and int(match.group(2)) < 24 and int(match.group(3)) < 60:
            key = "diary_time" if match.group(1) in ("diary", "дневник") else "plan_time"
            self.store.set_setting(key, f"{int(match.group(2)):02d}:{match.group(3)}")
        await self.send(
            f"Карточку дня присылаю в {self.store.setting('plan_time')}, про дневник спрашиваю в "
            f"{self.store.setting('diary_time')}. Задачи без времени напоминаю в {self.store.setting('remind_time')}."
            "\n\nПоменять: «присылай дела в 10:30» или /settings 10:30, /settings дневник 01:30")

    async def show_sos(self) -> None:
        await self.send(*views.sos_menu())

    # --- кнопки --------------------------------------------------------------

    async def on_callback(self, query: dict) -> None:
        answered = False

        async def ack(text: str | None = None) -> None:
            nonlocal answered
            if not answered:
                answered = True
                await self.answer(query["id"], text)

        if not self.is_owner(query.get("from")):
            await ack()
            return
        kind, _, rest = (query.get("data") or "").partition(":")
        message_id = (query.get("message") or {}).get("message_id")
        handler = {"t": self.cb_toggle, "rm": self.cb_reminder, "p": self.cb_plan, "cf": self.cb_confirm,
                   "cap": self.cb_capture, "rt": self.cb_retry, "sos": self.cb_sos}.get(kind)
        if handler is None:
            await ack("Кнопка устарела")
            return
        try:
            toast = await handler(rest.split(":"), message_id, ack)
        except (ValueError, IndexError):
            toast = "Кнопка устарела"
        await ack(toast)

    async def cb_toggle(self, args, message_id, ack):
        task = self.store.task(int(args[0]))
        today = self.clock.today()
        if task is None:
            return "Задачи уже нет"
        if task.id in self.store.done_ids(today):
            self.store.reopen_task(task.id)
            toast = "↩️ Вернул в работу"
        elif task.status == "open":
            self.store.complete_task(task.id)
            toast = random.choice(PRAISE)
        else:
            toast = None
        tracked = self.tracked_card()
        if not tracked or tracked["id"] != message_id:
            await self.edit(message_id, *self.card_view(today, morning=False))
        return toast

    async def cb_reminder(self, args, message_id, ack):
        row = self.store.reminder(int(args[0]))
        task = self.store.task(row["task_id"]) if row else None
        action = args[1]
        if task is None:
            await self.edit(message_id, "Напоминание устарело.")
            return None
        today = self.clock.today()
        title = h(task.title)
        if action == "done":
            following = None
            if task.status == "open":
                _, following = self.store.complete_task(task.id)
            extra = f"\nСледующий раз — {ru.short_date(following, today)}" if following else ""
            await self.edit(message_id, f"✅ <s>{title}</s>{extra}")
            return random.choice(PRAISE)
        if action in ("s15", "s60"):
            fire = self.store.snooze(task.id, 15 if action == "s15" else 60)
            await self.edit(message_id, f"⏰ {title}\nНапомню в {self.clock.local(fire):%H:%M}")
            return "Отложил"
        if action == "tm":
            moved = self.store.move_task(task.id, (today + timedelta(days=1)).isoformat(), KEEP, postpone=True)
            await self.edit(message_id, f"➡️ {title} — {ru.due_text(moved.due_date, moved.due_time, today)}")
            return "Перенёс на завтра"
        await self.edit(message_id, f"👌 {title}")
        return None

    async def cb_retry(self, args, message_id, ack):
        """После сбоя нейросети: повторить сообщение или записать его задачей."""
        payload = self.store.take_pending(int(args[0]))
        if payload is None:
            await self.edit(message_id, "Это уже неактуально.")
            return None
        if args[1] == "task":
            await self.edit(message_id, "📝 Записываю задачей.")
            await self.quick_capture(payload["text"], "")
            return None
        if args[1] == "diary":
            self.store.add_journal(payload["text"])
            await self.edit(message_id, "📓 Записал в дневник.")
            return None
        await self.edit(message_id, "🔁 Повторяю…")
        await ack("Повторяю")
        await self.on_text(payload["text"], reply=payload.get("reply"))
        return None

    async def cb_plan(self, args, message_id, ack):
        show = {"today": self.show_today, "all": self.show_all, "full": self.show_full}.get(args[0])
        if show:
            await ack()
            await show()
            return None
        return "Кнопка устарела"

    async def cb_confirm(self, args, message_id, ack):
        payload = self.store.take_pending(int(args[0]))
        if payload is None:
            await self.edit(message_id, "Это уже неактуально.")
            return None
        if args[1] != "y":
            await self.edit(message_id, "Ок, ничего не трогаю.")
            self.store.add_chat("assistant", "[владелец отказался от изменения]")
            return "Отменил"
        today = self.clock.today()
        lines = []
        for spec in payload.get("tasks", []) if payload["op"] == "add" else []:
            task = self.store.add_task(spec["title"], project_id=spec.get("project_id"), due_date=spec.get("date"))
            lines.append(f"➕ «{h(task.title)}» — {ru.due_text(task.due_date, task.due_time, today)}")
        for task_id in payload.get("ids", []):
            task = self.store.task(task_id)
            if task is None or task.status != "open":
                continue
            if payload["op"] == "drop":
                self.store.drop_task(task_id)
                lines.append(f"🗑 «{h(task.title)}»")
            else:
                day = payload.get("date")
                moment = KEEP if payload.get("keep_time") else payload.get("time")
                later = bool(task.due_date and day and day > task.due_date)
                moved = self.store.move_task(task_id, day, moment, postpone=later)
                lines.append(f"➡️ «{h(task.title)}» — {ru.due_text(moved.due_date, moved.due_time, today)}")
        await self.edit(message_id, "\n".join(lines) or "Менять нечего: это уже закрыто.")
        if lines:
            self.store.add_chat("assistant", "[владелец подтвердил: " + "; ".join(views.strip_tags(x) for x in lines) + "]")
        return "Готово"

    async def cb_sos(self, args, message_id, ack):
        await self.edit(message_id, *views.sos_card(args[0]))
        return None

    async def cb_capture(self, args, message_id, ack):
        task = self.store.task(int(args[0]))
        action = args[1]
        if task is None or task.status != "open":
            return "Уже неактуально"
        today = self.clock.today()
        if action == "x":
            self.store.drop_task(task.id)
            await self.edit(message_id, f"🗑 Убрал «{h(task.title)}»")
            return None
        if action == "nd":
            task = self.store.move_task(task.id, None, None)
        else:
            day = today if action == "d0" else today + timedelta(days=1)
            task = self.store.move_task(task.id, day.isoformat(), KEEP)
        when = ru.due_text(task.due_date, task.due_time, today)
        await self.edit(message_id, f"Записал: <b>{h(task.title)}</b> — {when}.", views.capture_keyboard(task.id))
        return None

    # --- утро и вечер --------------------------------------------------------

    def memory_texts(self) -> list[str]:
        return [r["text"] for r in self.store.memories()]

    async def llm_line(self, key: tuple[str, str], prompt: str, timeout: float) -> str | None:
        """Строчка от нейросети. Готовая кэшируется: повтор после сбоя отправки не тратит запрос."""
        if key in self._lines:
            return self._lines[key]
        if not self.llm.enabled:
            return None
        try:
            reply = await asyncio.to_thread(self.llm.chat, daily.WRITER, [{"role": "user", "content": prompt}],
                                            None, timeout)
        except LLMError as exc:
            log.warning("строка от нейросети не пришла: %s", exc)
            return None
        line = reply.text.strip()[:600] or None
        if line:
            self._lines = {k: v for k, v in self._lines.items() if k[1] >= key[1]}
            self._lines[key] = line
        return line

    def tracked_card(self) -> dict | None:
        """Последняя карточка «Сегодня»: её бот правит сам, когда что-то меняется."""
        try:
            return json.loads(self.store.setting("card") or "null")
        except ValueError:
            return None

    def card_view(self, day: date, morning: bool) -> tuple[str, dict | None]:
        data = daily.collect(self.store, day)
        try:
            saved = json.loads(self.store.setting("card_line") or "{}")
        except ValueError:
            saved = {}
        line = saved.get(day.isoformat())
        return views.card(data, views.md_to_html(line) if line else h(daily.plan_fallback(data)), morning)

    async def send_card(self, day: date, morning: bool) -> None:
        message_id = await self.send(*self.card_view(day, morning))
        if message_id:
            self.store.set_setting("card", json.dumps({"id": message_id, "day": day.isoformat(), "morning": morning}))

    async def refresh_card(self) -> None:
        """Перерисовать сегодняшнюю карточку. Ничего не изменилось или сообщение уже не правится — молча."""
        tracked = self.tracked_card()
        today = self.clock.today()
        if not tracked or tracked.get("day") != today.isoformat():
            return
        text, markup = self.card_view(today, tracked.get("morning", False))
        params = {"chat_id": self.owner, "message_id": tracked["id"], "text": text, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": True}}
        if markup is not None:
            params["reply_markup"] = markup
        try:
            await self._deliver("editMessageText", params)
        except TelegramError as exc:
            if "not modified" not in exc.description:
                log.info("карточку не обновил: %s", exc)

    async def send_plan(self, day: date) -> None:
        """Утренняя карточка: строка заряда от нейросети — одна на день, потом берётся из настроек."""
        data = daily.collect(self.store, day)
        line = await self.llm_line(("plan", day.isoformat()), daily.plan_prompt(data, self.memory_texts()), 90)
        if line:
            self.store.set_setting("card_line", json.dumps({day.isoformat(): line}, ensure_ascii=False))
        await self.send_card(day, morning=True)
        self.store.mark_day(day, "plan_sent_at")
        if data.focus_question == "new":
            self.store.add_chat("assistant", f"[Утром в карточке дня спросил про фокус недели: {views.FOCUS_NEW}]")
        elif data.focus_question == "continue":
            self.store.add_chat("assistant", f"[Утром в карточке дня спросил: продолжаем фокус «{data.focus_title}» "
                                             "или берём новый?]")
        elif not data.journal_today:
            self.store.add_chat("assistant", f"[Утром в карточке дня спросил для дневника: {views.DIARY_MORNING}]")

    async def send_diary(self, day: date) -> None:
        await self.send(views.DIARY_NIGHT)
        self.store.add_chat("assistant", f"[Ночью спросил для дневника: {views.DIARY_NIGHT}]")
        self.store.mark_day(day, "diary_sent_at")

    # --- расписание ----------------------------------------------------------

    async def tick(self) -> None:
        now = self.clock.now()
        local = self.clock.local(now)
        await self.fire_reminders(now)
        self.maybe_plan(local)
        await self.maybe_diary(local)
        self.maybe_backup(local)
        self.write_heartbeat()

    async def fire_reminders(self, now) -> None:
        today = self.clock.today()
        for row in self.store.due_reminders(now):
            task = self.store.task(row["task_id"])
            if task is None or task.status != "open":
                self.store.mark_reminder(row["id"], "cancelled")
                continue
            fire = parse_iso(row["fire_at"])
            due = self.store.due_moment(task)
            late = int((now - fire).total_seconds() // 60)
            text, markup = views.reminder_message(task, row["id"], self.clock.local(fire),
                                                  self.clock.local(due) if due else None, today, late)
            try:
                message_id = await self.send(text, markup)
            except TelegramError as exc:
                if exc.temporary:
                    raise  # повторим на следующем тике
                log.warning("напоминание %s не доставлено: %s", row["id"], exc)
                message_id = None
            self.store.mark_reminder(row["id"], "sent", message_id)
            self.store.reminder_fired(task.id)

    def maybe_plan(self, local) -> None:
        """Утренний список дел — раз в день, в plan_time; после 18:00 уже не шлём."""
        moment = local.time()
        day = local.date()
        if moment < parse_time(self.store.setting("plan_time")) or moment >= PLAN_DEADLINE:
            return
        row = self.store.day_row(day)
        if (row and row["plan_sent_at"]) or "plan" in self._busy:
            return
        self._busy.add("plan")
        self.spawn(self._run_plan(day))

    async def _run_plan(self, day: date) -> None:
        try:
            await self.send_plan(day)
        except TelegramError as exc:
            if not exc.temporary:
                log.warning("утренний список не отправлен: %s", exc)
                self.store.mark_day(day, "plan_sent_at")
        except Exception:
            log.exception("утренний список упал")
            self.store.mark_day(day, "plan_sent_at")
            if self.store.alert_due("plan", timedelta(hours=6)):
                await self.safe_send("⚠️ Не смог собрать утренний список дел. Ошибка в журнале.")
        finally:
            self._busy.discard("plan")

    async def maybe_diary(self, local) -> None:
        """Ночной вопрос для дневника: раз в сутки в diary_time. Если про день уже рассказал — не спрашивает."""
        start = parse_time(self.store.setting("diary_time"))
        since = (local.hour * 60 + local.minute - start.hour * 60 - start.minute) % 1440
        if since >= DIARY_WINDOW.total_seconds() // 60:
            return
        asked_on = (local - timedelta(minutes=since)).date()
        row = self.store.day_row(asked_on)
        if row and row["diary_sent_at"]:
            return
        about = self.store.journal_day()
        if self.store.journal_between(about, about):
            self.store.mark_day(asked_on, "diary_sent_at")
            return
        try:
            await self.send_diary(asked_on)
        except TelegramError as exc:
            if exc.temporary:
                raise
            log.warning("вопрос для дневника не отправлен: %s", exc)
            self.store.mark_day(asked_on, "diary_sent_at")

    def maybe_backup(self, local) -> None:
        if local.time() < time(3, 30):
            return
        day = local.date().isoformat()
        if self.store.setting("backup_day") == day:
            return
        folder = self.data_dir / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        self.store.backup(folder / f"assistant-{day}.sqlite3")
        self.store.set_setting("backup_day", day)
        for old in sorted(folder.glob("assistant-*.sqlite3"))[:-14]:
            old.unlink()

    def write_heartbeat(self) -> None:
        data = {"at": iso(self.clock.now()), "started": self.started, "version": __version__,
                "telegram": self.telegram_ok, "llm": self.llm.enabled,
                "llm_mode": self.agent.mode() if self.llm.enabled else None}
        path = self.data_dir / "heartbeat.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temporary, path)

    # --- запуск --------------------------------------------------------------

    async def startup(self) -> None:
        me = await self.call("getMe")
        self.telegram_ok = True
        log.info("бот @%s запущен, версия %s, нейросеть: %s", me.get("username"), __version__,
                 "есть" if self.llm.enabled else "нет")
        # При самом первом запуске старые сообщения боту не разбираем: из них вышли бы лишние задачи.
        await self.call("deleteWebhook", {"drop_pending_updates": not self.store.setting("tg_offset")})
        if not self.store.setting("tg_offset"):
            self.store.set_setting("tg_offset", 0)
        await self.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
        self.write_heartbeat()
        for task in self.store.heal_reminders():
            log.info("напоминание «%s» застряло в прошлом, теперь ближайшее — %s", task.title, task.due_date)
        seed.apply_counters(self.store)
        # Кто уже пользовался ботом, после выкладки получает по одному сообщению о каждой перемене вместе
        # с клавиатурой: 16.11.2026 — упрощение, затем карточка дня, фокус и дневник.
        notices = [self.store.setting("notice") or ""]
        for flag, text in (("simple_mode", views.SIMPLE_NOTICE), ("card_mode", views.CARD_NOTICE),
                           ("advice_mode", views.ADVICE_NOTICE)):
            if not self.store.setting(flag):
                if self.store.setting("welcomed"):
                    notices.append(text)
                self.store.set_setting(flag, self.clock.today().isoformat())
        if not self.store.setting("welcomed"):
            await self.welcome()
            self.store.set_setting("welcomed", iso(self.clock.now()))
        for text in filter(None, notices):
            await self.send(text, MENU)
        self.store.set_setting("notice", "")
        if self.llm.enabled:
            self.spawn(self.agent.detect_mode())

    async def welcome(self) -> None:
        local = self.clock.local_now()
        if local.time() >= parse_time(self.store.setting("plan_time")):
            self.store.mark_day(local.date(), "plan_sent_at")  # в первый день список уже не нужен
        await self.send(views.welcome_text(len(self.store.open_tasks()), self.store.setting("plan_time")), MENU)

    async def poll_loop(self) -> None:
        offset = int(self.store.setting("tg_offset", "0") or 0)
        delay = 1
        while not self.stopping:
            try:
                updates = await self.call("getUpdates", {"offset": offset, "timeout": 25,
                                                         "allowed_updates": ["message", "callback_query"]}, 40)
                self.telegram_ok, delay = True, 1
            except TelegramError as exc:
                self.telegram_ok = False
                wait = 30 if exc.code == 409 else (exc.retry_after or delay)
                delay = min(delay * 2, 60)
                log.warning("getUpdates: %s; жду %s с", exc, wait)
                await asyncio.sleep(wait)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                self.store.set_setting("tg_offset", offset)
                self.spawn(self.handle_update(update))

    async def scheduler_loop(self) -> None:
        while not self.stopping:
            try:
                await self.tick()
            except TelegramError as exc:
                log.warning("Telegram недоступен на тике: %s", exc)
            except Exception as exc:
                log.exception("сбой планировщика")
                if self.store.alert_due("tick", timedelta(hours=1)):
                    await self.safe_send(f"⚠️ Сбой планировщика ({type(exc).__name__}). Напоминания могут "
                                         "задержаться, ошибка в журнале.")
            await asyncio.sleep(TICK_SECONDS)

    async def run(self) -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, AttributeError, ValueError):
                pass
        while True:
            try:
                await self.startup()
                break
            except TelegramError as exc:
                if exc.code in (401, 404):
                    raise SystemExit("Telegram не принял токен бота: проверь TELEGRAM_BOT_TOKEN") from None
                self.telegram_ok = False
                self.write_heartbeat()
                log.warning("Telegram недоступен при запуске: %s; повтор через 10 с", exc)
                await asyncio.sleep(10)
        loops = [asyncio.create_task(self.poll_loop()), asyncio.create_task(self.scheduler_loop())]
        await stop.wait()
        self.stopping = True
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        log.info("бот остановлен")
