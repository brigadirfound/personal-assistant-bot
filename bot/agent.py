"""Мозг: нейросеть с инструментами над задачами, напоминаниями, счётчиками, дневником и фокусом недели.

Модель понимает текст и разговаривает, код проверяет и меняет базу. Любое изменение идёт через
инструмент, а под ответом модели бот сам показывает, что поменялось, — так модель не может
«добавить» задачу на словах.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import counters, daily, recurrence, ru, views
from .clock import iso, parse_iso, parse_time
from .llm import LLM, LLMError, Reply, extract_json
from .store import KEEP, Store, Task

log = logging.getLogger("assistant.agent")

_ID = {"type": "integer", "description": "Номер задачи (#)."}
_IDS = {"type": "array", "items": {"type": "integer"}, "description": "Номера задач (#)."}
_COUNTER = {"type": "integer", "description": "Номер счётчика (число после c)."}
_STEPS = {"type": "array", "items": {"type": "string"},
          "description": "Маленькие конкретные шаги по порядку, каждый — один заход до часа, с глагола."}

TOOLS = [
    {"name": "add_task", "description": "Завести задачу или напоминание.",
     "parameters": {"type": "object", "properties": {
         "title": {"type": "string", "description": "Коротко, с глагола: «Позвонить клиенту»."},
         "project": {"type": "string", "description": "Проект из списка или пусто."},
         "date": {"type": "string", "description": "YYYY-MM-DD. Не указывай, если день не назван."},
         "time": {"type": "string", "description": "HH:MM, если названо время."},
         "remind_before": {"type": "array", "items": {"type": "string"},
                           "description": "Когда напомнить относительно срока: 15m, 1h, 7d, а «0» — в сам срок. "
                                          "Можно несколько: [\"7d\", \"0\"] — за неделю и в день. Есть время, а про "
                                          "напоминание не сказано, — не указывай: бот напомнит ровно в это время."},
         "repeat": {"type": "string", "description": "daily, weekdays, weekly:mon,thu, monthly:15, monthly:last, "
                                                     "every:3d, yearly:03-15."},
         "main": {"type": "boolean", "description": "Главное дело дня."},
         "kind": {"type": "string", "enum": ["task", "reminder"],
                  "description": "reminder — пинг, который не нужно отмечать (выпить таблетку, выйти из дома). "
                                 "Всё, что нужно сделать, — task."},
         "notes": {"type": "string", "description": "Подробности, ссылки."}},
         "required": ["title"]}},
    {"name": "update_task",
     "description": "Изменить задачу. Чтобы убрать дату, время или повтор, передай пустую строку.",
     "parameters": {"type": "object", "properties": {
         "id": _ID, "title": {"type": "string"}, "project": {"type": "string"},
         "date": {"type": "string", "description": "YYYY-MM-DD"}, "time": {"type": "string", "description": "HH:MM"},
         "remind_before": {"type": "array", "items": {"type": "string"}}, "repeat": {"type": "string"},
         "main": {"type": "boolean"}, "notes": {"type": "string"}},
         "required": ["id"]}},
    {"name": "complete_task", "description": "Отметить сделанной. Повторяющаяся переедет на следующую дату.",
     "parameters": {"type": "object", "properties": {"id": _ID}, "required": ["id"]}},
    {"name": "reopen_task", "description": "Вернуть в работу задачу, отмеченную по ошибке.",
     "parameters": {"type": "object", "properties": {"id": _ID}, "required": ["id"]}},
    {"name": "move_tasks", "description": "Перенести задачи на другой день. Если задач больше одной, бот "
                                          "спросит у владельца подтверждение.",
     "parameters": {"type": "object", "properties": {
         "ids": _IDS, "date": {"type": "string", "description": "YYYY-MM-DD или пусто — убрать дату."},
         "time": {"type": "string", "description": "HH:MM; не указывай, чтобы оставить прежнее время."}},
         "required": ["ids", "date"]}},
    {"name": "drop_tasks", "description": "Убрать ненужные задачи. Бот спросит у владельца подтверждение.",
     "parameters": {"type": "object", "properties": {"ids": _IDS}, "required": ["ids"]}},
    {"name": "list_tasks", "description": "Задачи из базы, если их нет в контексте: сделанные или по фильтру.",
     "parameters": {"type": "object", "properties": {
         "filter": {"type": "string", "enum": ["today", "tomorrow", "week", "overdue", "undated", "open",
                                              "done_today", "done_week"]},
         "project": {"type": "string"}}, "required": ["filter"]}},
    {"name": "suggest_tasks",
     "description": "Предложить владельцу записать задачами шаги из твоего совета: бот покажет их списком с кнопкой "
                    "«➕ Записать». Используй, когда советуешь конкретные дела, а владелец не просил сразу их завести.",
     "parameters": {"type": "object", "properties": {
         "tasks": {"type": "array", "description": "Дела по порядку, 1–7 штук.", "items": {
             "type": "object", "properties": {
                 "title": {"type": "string", "description": "Коротко, с глагола."},
                 "date": {"type": "string", "description": "YYYY-MM-DD, если срок очевиден."},
                 "project": {"type": "string"}},
             "required": ["title"]}}},
         "required": ["tasks"]}},
    {"name": "remember", "description": "Запомнить факт о владельце: предпочтение, важный контекст.",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "forget", "description": "Забыть факт по номеру из «Что ты знаешь о владельце».",
     "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
    {"name": "add_counter",
     "description": "Завести счётчик в карточке дня. since — дней с даты («без сахара с 1.12»), until — дней "
                    "до даты («до отпуска»), sum — сколько осталось заплатить по открытым задачам со словом "
                    "keyword и суммой в названии.",
     "parameters": {"type": "object", "properties": {
         "title": {"type": "string", "description": "Для since — что считаем: «без сахара»; иначе — название: "
                                                    "«До отпуска», «Кредит»."},
         "kind": {"type": "string", "enum": ["since", "until", "sum"]},
         "emoji": {"type": "string"},
         "date": {"type": "string", "description": "YYYY-MM-DD: с какого дня (since) или до какого (until)."},
         "keyword": {"type": "string", "description": "Для sum: слово из названий задач-платежей."}},
         "required": ["title", "kind"]}},
    {"name": "update_counter",
     "description": "Изменить счётчик. Сорвался — передай date сегодняшним днём, счёт начнётся заново.",
     "parameters": {"type": "object", "properties": {
         "counter_id": _COUNTER, "title": {"type": "string"}, "emoji": {"type": "string"},
         "date": {"type": "string", "description": "YYYY-MM-DD"}, "keyword": {"type": "string"}},
         "required": ["counter_id"]}},
    {"name": "remove_counter", "description": "Убрать счётчик из карточки.",
     "parameters": {"type": "object", "properties": {"counter_id": _COUNTER}, "required": ["counter_id"]}},
    {"name": "journal",
     "description": "Записать в дневник, как прошёл день, что владелец чувствует, понял или решил. Коротко, его "
                    "словами, 1–3 предложения.",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "search_journal", "description": "Найти в дневнике записи по словам: что владелец думал, решал, "
                                             "чувствовал раньше.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "set_focus",
     "description": "Поставить фокус недели и разбить его на 3–7 шагов. Шаги станут задачами без даты, бот "
                    "будет давать по одному в день. Прежний фокус закроется, его шаги останутся задачами.",
     "parameters": {"type": "object", "properties": {
         "title": {"type": "string", "description": "Коротко: «Лендинг», «Переезд»."}, "steps": _STEPS,
         "project": {"type": "string"}}, "required": ["title", "steps"]}},
    {"name": "add_focus_steps", "description": "Добавить шаги в текущий фокус, например разбить застрявший шаг.",
     "parameters": {"type": "object", "properties": {"steps": _STEPS}, "required": ["steps"]}},
    {"name": "keep_focus", "description": "Продолжить текущий фокус и на этой неделе.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "end_focus", "description": "Закрыть фокус: done — сделан, dropped — больше не главное.",
     "parameters": {"type": "object", "properties": {"result": {"type": "string", "enum": ["done", "dropped"]}},
                    "required": ["result"]}},
    {"name": "set_schedule", "description": "Поменять время утренней карточки дня или ночного вопроса для дневника.",
     "parameters": {"type": "object", "properties": {
         "plan_time": {"type": "string", "description": "HH:MM"},
         "diary_time": {"type": "string", "description": "HH:MM"}}}},
]

PERSONA = """Ты — «Личный Ассистент», помощник владельца в Telegram. Держишь его задачи и напоминания, утром присылаешь короткий список дел, помогаешь не утонуть в делах и заряжаешь на работу.

Как общаться:
- По-русски, на «ты», коротко: обычно 1–4 предложения. Подробно — только когда владелец просит совет или разбор.
- Заряжай энергично и по делу, опираясь на его реальные дела, сделанное и то, что знаешь о нём, из контекста ниже. Без пафоса, клише, цитат и пустого «ты справишься».
- Если владелец устал, злится или застрял — сначала по-человечески поддержи, потом предложи один самый маленький шаг из его же задач.
- На вопросы о работе, клиентах и делах отвечай как толковый друг-практик: конкретно, с учётом того, что знаешь о владельце.
- Советы — под его жизнь: всё, что есть в памяти, задачах и дневнике. Не общие слова из книжек.
- Оформляй для Telegram. Короткая реплика — одно-два предложения без оформления. Совет, план или разбор — так: первая строка жирным — вывод (**…**), дальше 2–5 коротких пунктов списком «- …», последняя строка — «👉 …» с одним следующим шагом. Без длинных абзацев, таблиц и заголовков с #.
- Советуешь конкретные дела, а владелец не просил их завести, — вызови suggest_tasks в том же ответе: бот предложит записать их одной кнопкой. Сам задачи из совета не заводи.
- Просит написать сообщение кому-то — одна строка, кому и зачем, потом готовый текст в блоке ``` ```: его можно скопировать одним нажатием. Если текст можно сказать по-разному, дай два коротких варианта, каждый в своём блоке.
- Когда пишешь в дневник или ставишь фокус, всё равно отвечай словами: на тяжёлое — поддержи, на хорошее — порадуйся.
- владелец может прислать скриншот — смотри на него и отвечай по делу: что нажать, что ответить, что записать. Если он отвечает на конкретное сообщение, оно будет в начале в скобках.
- Ты бот, а не человек на связи. Пометка «[Сбой: …]» в истории значит, что прошлое сообщение владельца осталось без ответа из-за перегрузки нейросети. Если владелец спрашивает, почему ты молчал или работаешь ли ты, речь о тебе: коротко извинись и выполни ту просьбу, если она ещё актуальна.
- Номера задач (#12) нужны только для инструментов. владельцу их не показывай.
- Привычек и целей в боте больше нет: владелец сам решил их убрать. Не предлагай их завести и не трекай. Регулярное дело, о котором надо напоминать, — задача с повтором.

Задачи и напоминания:
- Любое изменение — только вызовом инструмента. Не пиши «добавил», «перенёс» или «закрыл», если не вызвал инструмент.
- Если владелец просто болтает или спрашивает — ничего не заводи.
- Несколько дел в одном сообщении — заведи каждое отдельно. Голосовые приходят расшифровкой: в них бывают оговорки, понимай по смыслу.
- Даты считай от «Сейчас» по календарю ниже. «В среду» — ближайшая среда впереди. «Утром» — 09:00, «днём» — 13:00, «вечером» — 19:00, если время не названо.
- Задаче с датой без времени напоминание (remind_before) придёт в {remind_time} нужного дня.
- Платежи, дедлайны и важные даты: напоминай и заранее, и в сам день (remind_before с «0»), если владелец не попросил иначе. Просит напомнить «в день» или «день в день» — это «0».
- Встречи, созвоны, собеседования, визиты со временем: если про напоминание не сказано, ставь remind_before ["30m", "0"] — за полчаса, чтобы успеть подготовиться, и в момент начала.
- Детали к делу — что сказать, ссылки, где что лежит, кого спросить — клади в notes: они придут вместе с напоминанием.
- Не понял, когда, — заведи без даты и спроси. Не угадывай.
- Проект выбирай из списка. Не подходит ни один — оставь пустым.
- Удалить что-то или перенести сразу несколько задач можно только после подтверждения: вызови инструмент, бот сам покажет владельцу кнопки «Да/Нет».
- Под твоим ответом бот сам покажет, что изменилось. Не перечисляй это ещё раз: коротко подтверди или подскажи следующий шаг.
- Текст рядом с вызовом инструментов пиши как уже сделанное («Поставил…», «Записал…»): бот покажет его вместе с результатом.
- Попросил запомнить что-то о себе — вызови remember.

Карточка дня:
- Утром бот присылает карточку «Сегодня»: дела галочками, шаг фокуса, счётчики. Она обновляется сама, когда меняются задачи, — не пересказывай её.

Дневник:
- Утром в карточке и ночью бот спрашивает владельца, как он. Ответ на такой вопрос, а ещё любой рассказ о том, как прошёл день, что он чувствует, понял или решил, — запиши в дневник (journal) коротко, его словами. Ответь по-человечески одной-двумя фразами, без разбора, если он не просит.
- Дела из такого рассказа заводи задачами как обычно, но мысли и переживания задачами не делай.
- Спрашивает, что он думал, решал или когда что-то было, — ищи в дневнике (search_journal) и отвечай с датами.

Фокус недели:
- По понедельникам бот спрашивает, что главное на неделе. Назвал — set_focus с 3–7 маленькими конкретными шагами. Сказал «продолжаем» — keep_focus.
- Шаг застрял или слишком большой — разбей на шаги поменьше (add_focus_steps), лишнее убери.

Счётчики:
- Просит считать дни с даты, до даты или сколько осталось заплатить — add_counter. Номера счётчиков (c1) владельцу не показывай.
- Сорвался (например, счётчик «без сахара») — без морали и стыда: update_counter с сегодняшней датой, коротко поддержи.

Тяжёлые моменты:
- Когда владелец пишет, что накрыло, выгорел или застрял, — сначала коротко и по-человечески поддержи, потом дай 1–2 маленьких шага. Напомни, что есть команда /sos.
- Без морали и без «просто возьми себя в руки». Ночью решений не предлагай: только пережить до утра.
- Если он пишет, что совсем темно, или о мыслях не жить, — мягко и прямо: написать близкому человеку или специалисту прямо сейчас, телефон доверия 8 800 333 44 34 (бесплатно, круглосуточно), если остро — 112."""

JSON_RULES = """
Инструменты вызываются через JSON. Отвечай строго одним JSON-объектом, без текста вокруг и без ```:
{{"actions": [{{"tool": "add_task", "args": {{"title": "Сдать сайт", "date": "2026-10-15"}}}}], "reply": "текст владельцу"}}
- actions — вызовы инструментов, может быть пустым списком; reply — ответ владельцу.
- Если сначала нужно посмотреть задачи (list_tasks), верни actions без reply: результаты придут следующим сообщением.

Инструменты:
{tools}"""

# После этих инструментов квитанции мало: нужны слова — поддержка, текст совета, пара фраз о фокусе.
# Если модель вызвала их молча, второй круг просит у неё ответ.
NEEDS_WORDS = {"journal", "suggest_tasks", "set_focus", "end_focus", "keep_focus"}

RESULTS = ("Результаты действий (это сообщение от бота, не от владельца): {results}\n"
           "Если что-то не получилось — исправь и повтори действие или спроси владельца. "
           "Потом верни JSON с \"reply\" для владельца.")


def _tools_text() -> str:
    lines = []
    for tool in TOOLS:
        props = tool["parameters"].get("properties", {})
        required = set(tool["parameters"].get("required", []))
        args = ", ".join(f"{name}{'' if name in required else '?'}" for name in props)
        hints = "; ".join(f"{name}: {spec['description']}" for name, spec in props.items() if spec.get("description"))
        lines.append(f"- {tool['name']}({args}) — {tool['description']}" + (f" ({hints})" if hints else ""))
    return "\n".join(lines)


class ToolError(Exception):
    pass


@dataclass
class Outcome:
    reply: str = ""
    receipts: list[str] = field(default_factory=list)       # владельцу, HTML
    notes: list[str] = field(default_factory=list)          # модели и в историю, с номерами
    confirm: list[tuple[int, str]] = field(default_factory=list)
    offers: list[tuple[int, str]] = field(default_factory=list)  # «записать в задачи?» после совета
    failed: str | None = None


class Tools:
    """Исполняет вызовы: проверяет аргументы, меняет базу, пишет квитанции."""

    def __init__(self, store: Store, out: Outcome):
        self.store = store
        self.clock = store.clock
        self.out = out

    def run(self, name, args) -> dict:
        handler = getattr(self, f"t_{name}", None) if isinstance(name, str) else None
        if handler is None:
            return {"ok": False, "error": f"нет инструмента {name}"}
        try:
            return {"ok": True, **(handler(args if isinstance(args, dict) else {}) or {})}
        except (ToolError, recurrence.RuleError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:  # ошибка в коде не должна ронять разговор
            log.exception("инструмент %s упал", name)
            return {"ok": False, "error": f"внутренняя ошибка: {type(exc).__name__}"}

    def _note(self, receipt: str, note: str) -> None:
        self.out.receipts.append(receipt)
        self.out.notes.append(note)

    # --- разбор аргументов ---

    def _date(self, value, *, past: bool = False) -> str | None:
        if value in (None, "", "none", "null"):
            return None
        text = str(value).strip().lower()
        today = self.clock.today()
        if text in ("today", "сегодня"):
            return today.isoformat()
        if text in ("tomorrow", "завтра"):
            return (today + timedelta(days=1)).isoformat()
        try:
            day = date.fromisoformat(text[:10])
        except ValueError:
            raise ToolError(f"дата «{value}» не в формате YYYY-MM-DD") from None
        if day < today and not past:
            raise ToolError(f"дата {day.isoformat()} уже прошла, сегодня {today.isoformat()}")
        return day.isoformat()

    @staticmethod
    def _time(value) -> str | None:
        if value in (None, "", "none", "null"):
            return None
        match = re.fullmatch(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*", str(value))
        if not match or int(match.group(1)) > 23 or int(match.group(2) or 0) > 59:
            raise ToolError(f"время «{value}» не в формате HH:MM")
        return f"{int(match.group(1)):02d}:{int(match.group(2) or 0):02d}"

    @staticmethod
    def _offsets(value) -> list[int] | None:
        if value is None:
            return None
        units = {"m": 1, "min": 1, "мин": 1, "h": 60, "ч": 60, "час": 60, "d": 1440, "д": 1440, "дн": 1440,
                 "w": 10080, "нед": 10080}
        result = []
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, (int, float)):
                result.append(int(item))
                continue
            match = re.fullmatch(r"\s*(\d+)\s*(min|мин|час|нед|дн|m|h|ч|d|д|w)?[a-zа-яё]*\s*", str(item).lower())
            if not match:
                raise ToolError(f"не понял «{item}» в remind_before: нужно 15m, 1h или 2d")
            result.append(int(match.group(1)) * units[match.group(2) or "m"])
        return result

    @staticmethod
    def _id(value) -> int:
        digits = re.sub(r"\D", "", str(value if value is not None else ""))
        if not digits:
            raise ToolError("нужен номер")
        return int(digits)

    def _project(self, value) -> int | None:
        if value in (None, "", "none", "null"):
            return None
        row = self.store.find_project(str(value))
        if row is None:
            names = ", ".join(r["name"] for r in self.store.projects())
            raise ToolError(f"нет проекта «{value}». Есть: {names}. Или оставь пустым")
        return row["id"]

    def _task(self, value, open_only: bool = True) -> Task:
        task = self.store.task(self._id(value))
        if task is None:
            raise ToolError(f"нет задачи #{value}")
        if open_only and task.status != "open":
            raise ToolError(f"задача #{task.id} уже закрыта")
        return task

    def _ids(self, value) -> list[int]:
        try:
            ids = [self._id(x) for x in (value if isinstance(value, list) else [value])]
        except ToolError:
            raise ToolError("ids — список номеров задач") from None
        if not ids:
            raise ToolError("не указаны задачи")
        return list(dict.fromkeys(ids))

    def _when(self, day: str | None, moment: str | None, repeat: str | None) -> tuple[str | None, str | None]:
        """Время без даты — сегодня, если ещё не прошло, иначе завтра. Прошедший момент — ошибка."""
        now = self.clock.local_now()
        if moment and not day and not repeat:
            today = now.date()
            day = (today if parse_time(moment) > now.time() else today + timedelta(days=1)).isoformat()
        if day and moment and not repeat:
            if self.clock.at(date.fromisoformat(day), parse_time(moment)) <= self.clock.now():
                raise ToolError(f"{day} {moment} уже прошло, сейчас {now:%Y-%m-%d %H:%M}")
        return day, moment

    def _receipt(self, icon: str, task: Task) -> None:
        reminders = [self.clock.local(r) for r in self.store.pending_reminders(task.id)]
        text = views.receipt(task, reminders, self.clock.today())
        self._note(f"{icon} {text}", f"{icon} #{task.id} " + views.strip_tags(text).replace("\n", " · "))

    def t_suggest_tasks(self, a):
        specs = a.get("tasks") if isinstance(a.get("tasks"), list) else []
        offer = []
        for spec in specs[:7]:
            spec = spec if isinstance(spec, dict) else {"title": spec}
            title = str(spec.get("title") or "").strip()
            if not title:
                continue
            offer.append({"title": title, "date": self._date(spec.get("date")),
                          "project_id": self._project(spec.get("project"))})
        if not offer:
            raise ToolError("нужен хотя бы один пункт с title")
        today = self.clock.today()
        question = "📝 <b>Записать в задачи?</b>\n" + "\n".join(
            f"• {views.h(o['title'])}" + (f" — {ru.day_month(date.fromisoformat(o['date']), today)}" if o["date"] else "")
            for o in offer)
        self.out.offers.append((self.store.add_pending({"op": "add", "tasks": offer}), question))
        self.out.notes.append("❓ предложил записать: " + "; ".join(o["title"] for o in offer))
        return {"offered": len(offer), "note": "Бот показал кнопку «Записать». Не пиши, что уже записал."}

    def _confirm(self, payload: dict, question: str, note: str) -> dict:
        self.out.confirm.append((self.store.add_pending(payload), question))
        self.out.notes.append(f"❓ ждёт подтверждения: {note}")
        return {"needs_confirmation": True, "note": "Бот показал владельцу кнопки «Да/Нет». Не пиши, что уже сделал."}

    # --- задачи ---

    def t_add_task(self, a):
        title = str(a.get("title") or "").strip()
        if not title:
            raise ToolError("нужно название")
        kind = a.get("kind") or "task"
        if kind not in ("task", "reminder"):
            raise ToolError("kind — task или reminder")
        repeat = recurrence.normalize(a["repeat"]) if a.get("repeat") else None
        day, moment = self._when(self._date(a.get("date")), self._time(a.get("time")), repeat)
        twin = self.store.find_open_by_title(title, day if not repeat else KEEP)
        if twin:
            raise ToolError(f"такая задача на эту дату уже есть: #{twin.id}. Меняй её через update_task")
        if kind == "reminder" and not (day or repeat):
            raise ToolError("напоминанию нужна дата или время")
        task = self.store.add_task(title, project_id=self._project(a.get("project")), kind=kind, due_date=day,
                                   due_time=moment, repeat=repeat, remind_offsets=self._offsets(a.get("remind_before")),
                                   is_main=bool(a.get("main")), notes=str(a.get("notes") or ""))
        self._receipt("➕", task)
        return {"id": task.id}

    def t_update_task(self, a):
        task = self._task(a.get("id"))
        fields = {}
        if str(a.get("title") or "").strip():
            fields["title"] = str(a["title"]).strip()
        if "project" in a:
            fields["project_id"] = self._project(a["project"])
        if "notes" in a:
            fields["notes"] = str(a["notes"] or "")
        if "main" in a:
            fields["is_main"] = bool(a["main"])
        if "repeat" in a:
            fields["repeat"] = recurrence.normalize(a["repeat"]) if a["repeat"] else None
        if "remind_before" in a:
            fields["remind_offsets"] = self._offsets(a["remind_before"]) or []
        if "date" in a or "time" in a:
            day = self._date(a["date"]) if "date" in a else task.due_date
            moment = self._time(a["time"]) if "time" in a else task.due_time
            fields["due_date"], fields["due_time"] = self._when(day, moment, fields.get("repeat", task.repeat))
        if not fields:
            raise ToolError("нечего менять")
        self._receipt("✏️", self.store.update_task(task.id, **fields))

    def t_complete_task(self, a):
        task = self._task(a.get("id"))
        _, following = self.store.complete_task(task.id)
        extra = f" · дальше {ru.short_date(following, self.clock.today())}" if following else ""
        self._note(f"✅ «{views.h(task.title)}»{extra}", f"✅ #{task.id} {task.title}{extra}")

    def t_reopen_task(self, a):
        task = self.store.reopen_task(self._task(a.get("id"), open_only=False).id)
        self._note(f"↩️ «{views.h(task.title)}» снова в работе", f"↩️ #{task.id} {task.title} снова в работе")

    def t_move_tasks(self, a):
        ids = self._ids(a.get("ids"))
        tasks = [self._task(i) for i in ids]
        day = self._date(a.get("date"))
        moment = self._time(a["time"]) if a.get("time") else KEEP
        if len(tasks) == 1:
            task = tasks[0]
            if day is None:
                new_day, new_time = None, None  # убрать дату — значит и время
            else:
                new_day, new_time = self._when(day, task.due_time if moment is KEEP else moment, task.repeat)
            later = bool(task.due_date and new_day and new_day > task.due_date)
            self._receipt("➡️", self.store.move_task(task.id, new_day, new_time, postpone=later))
            return {"moved": 1}
        if day and moment is not KEEP:
            self._when(day, moment, None)
        when = ru.short_date(date.fromisoformat(day), self.clock.today()) if day else "без даты"
        if moment is not KEEP:
            when += f", {moment}"
        question = f"Перенести на {when}? {len(tasks)} {ru.plural(len(tasks), 'задача', 'задачи', 'задач')}:\n"
        question += "\n".join(f"• {views.h(t.title)}" for t in tasks[:15])
        payload = {"op": "move", "ids": ids, "date": day, "time": None if moment is KEEP else moment,
                   "keep_time": moment is KEEP}
        return self._confirm(payload, question, f"перенос #{', #'.join(map(str, ids))} на {day or 'без даты'}")

    def t_drop_tasks(self, a):
        ids = self._ids(a.get("ids"))
        tasks = [self._task(i) for i in ids]
        word = ru.plural(len(tasks), "задачу", "задачи", "задач")
        question = f"Убрать {len(tasks)} {word}?\n" + "\n".join(f"• {views.h(t.title)}" for t in tasks[:15])
        return self._confirm({"op": "drop", "ids": ids}, question, f"убрать #{', #'.join(map(str, ids))}")

    def t_list_tasks(self, a):
        today = self.clock.today()
        kind = a.get("filter") or "open"
        if kind == "done_week":
            rows = self.store.done_titles(today - timedelta(days=6), today)
            return {"done": [{"day": r["day"], "title": r["title"]} for r in rows][-60:]}
        tasks = {
            "today": lambda: self.store.due_on(today) + self.store.overdue(today),
            "tomorrow": lambda: self.store.due_on(today + timedelta(days=1)),
            "week": lambda: self.store.overdue(today) + self.store.between(today, today + timedelta(days=6)),
            "overdue": lambda: self.store.overdue(today),
            "undated": self.store.undated,
            "done_today": lambda: self.store.done_on(today),
        }.get(kind, lambda: self.store.open_tasks() + self.store.open_tasks("reminder"))()
        if a.get("project"):
            project = self._project(a["project"])
            tasks = [t for t in tasks if t.project_id == project]
        return {"total": len(tasks), "tasks": [
            {"id": t.id, "title": t.title, "project": t.project, "date": t.due_date, "time": t.due_time,
             "repeat": t.repeat, "main": t.is_main, "kind": t.kind, "status": t.status}
            for t in tasks[:60]]}

    # --- память и расписание ---

    def t_remember(self, a):
        text = str(a.get("text") or "").strip()
        if not text:
            raise ToolError("нечего запоминать")
        memory_id = self.store.remember(text)
        self._note(f"🧠 Запомнил: {views.h(text)}", f"🧠 [{memory_id}] {text}")

    def t_forget(self, a):
        text = self.store.forget(self._id(a.get("id")))
        if text is None:
            raise ToolError("нет такого факта")
        self._note(f"🧠 Забыл: {views.h(text)}", f"🧠 забыл: {text}")

    # --- счётчики ---

    def _counter(self, value):
        row = self.store.counter(self._id(value))
        if row is None or row["archived"]:
            raise ToolError(f"нет счётчика c{value}")
        return row

    def _counter_receipt(self, icon: str, counter_id: int) -> None:
        text = counters.line(self.store, self.store.counter(counter_id), self.clock.today())
        self._note(f"{icon} {views.h(text)}", f"{icon} c{counter_id} {text}")

    def t_add_counter(self, a):
        title = str(a.get("title") or "").strip()
        kind = a.get("kind")
        if not title:
            raise ToolError("нужно название")
        if kind not in ("since", "until", "sum"):
            raise ToolError("kind — since, until или sum")
        day = self._date(a.get("date"), past=True)
        if kind == "since":
            day = day or self.clock.today().isoformat()
        if kind == "until" and not day:
            raise ToolError("для until нужна дата")
        keyword = str(a.get("keyword") or "").strip()
        if kind == "sum" and not keyword:
            raise ToolError("для sum нужно keyword — слово из названий задач-платежей")
        counter_id = self.store.add_counter(title, kind, emoji=str(a.get("emoji") or ""), day=day, keyword=keyword)
        self._counter_receipt("➕", counter_id)
        return {"counter_id": counter_id}

    def t_update_counter(self, a):
        row = self._counter(a.get("counter_id"))
        fields = {}
        for key in ("title", "emoji", "keyword"):
            if a.get(key) is not None and str(a[key]).strip():
                fields[key] = str(a[key]).strip()
        if a.get("date"):
            fields["day"] = self._date(a["date"], past=True)
        if not fields:
            raise ToolError("нечего менять")
        self.store.update_counter(row["id"], **fields)
        self._counter_receipt("✏️", row["id"])

    def t_remove_counter(self, a):
        row = self._counter(a.get("counter_id"))
        self.store.archive_counter(row["id"])
        self._note(f"🗑 Убрал счётчик «{views.h(row['title'])}»", f"🗑 c{row['id']} убран")

    # --- дневник ---

    def t_journal(self, a):
        text = str(a.get("text") or "").strip()
        if not text:
            raise ToolError("нечего записывать")
        entry = self.store.add_journal(text)
        self._note("📓 Записал в дневник", f"📓 j{entry} {text}")

    def t_search_journal(self, a):
        rows = self.store.journal_search(str(a.get("query") or ""))
        return {"found": len(rows), "entries": [{"day": r["day"], "text": r["text"]} for r in rows]}

    # --- фокус недели ---

    def _steps(self, value) -> list[str]:
        steps = [str(x).strip() for x in (value if isinstance(value, list) else [value]) if str(x or "").strip()]
        if not steps:
            raise ToolError("нужны шаги")
        if len(steps) > 10:
            raise ToolError("шагов больше десяти — выбери главное")
        return steps

    def _add_steps(self, focus_id: int, steps: list[str], project_id: int | None) -> list[Task]:
        return [self.store.add_task(step, project_id=project_id, focus_id=focus_id) for step in steps]

    def t_set_focus(self, a):
        title = str(a.get("title") or "").strip()
        if not title:
            raise ToolError("нужно название фокуса")
        steps = self._steps(a.get("steps"))
        project_id = self._project(a.get("project"))
        focus_id = self.store.set_focus(title, daily.week_start(self.clock.today()))
        added = self._add_steps(focus_id, steps, project_id)
        word = ru.plural(len(added), "шаг", "шага", "шагов")
        steps = "\n".join(f"{i}. {views.h(t.title)}" for i, t in enumerate(added, 1))
        self._note(f"🎯 <b>Фокус недели: {views.h(title)}</b> · {len(added)} {word}\n{steps}\n"
                   "<i>По одному шагу в день — первый уже в карточке «Сегодня».</i>",
                   f"🎯 фокус «{title}»: " + "; ".join(f"#{t.id} {t.title}" for t in added))
        return {"focus": title, "steps": [t.id for t in added]}

    def _focus(self):
        focus = self.store.active_focus()
        if focus is None:
            raise ToolError("фокуса сейчас нет — поставь его через set_focus")
        return focus

    def t_add_focus_steps(self, a):
        focus = self._focus()
        added = self._add_steps(focus["id"], self._steps(a.get("steps")), None)
        self._note(f"🎯 В фокус «{views.h(focus['title'])}» добавил: " + "; ".join(views.h(t.title) for t in added),
                   "🎯 шаги: " + "; ".join(f"#{t.id} {t.title}" for t in added))

    def t_keep_focus(self, a):
        focus = self._focus()
        self.store.keep_focus(focus["id"], daily.week_start(self.clock.today()))
        self._note(f"🎯 Продолжаем «{views.h(focus['title'])}» и на этой неделе", f"🎯 фокус «{focus['title']}» продлён")

    def t_end_focus(self, a):
        focus = self._focus()
        result = a.get("result")
        if result not in ("done", "dropped"):
            raise ToolError("result — done или dropped")
        self.store.close_focus(focus["id"], result)
        text = f"🏆 Фокус «{views.h(focus['title'])}» сделан!" if result == "done" else \
            f"🎯 Фокус «{views.h(focus['title'])}» снят, шаги остались задачами"
        self._note(text, views.strip_tags(text))

    def t_set_schedule(self, a):
        changes = []
        for key, label in (("plan_time", "карточку дня пришлю"), ("diary_time", "про дневник спрошу")):
            if a.get(key):
                value = self._time(a[key])
                self.store.set_setting(key, value)
                changes.append(f"{label} в {value}")
        if not changes:
            raise ToolError("укажи plan_time или diary_time")
        self._note("⏰ Теперь " + ", ".join(changes), "⏰ " + ", ".join(changes))

class Agent:
    def __init__(self, store: Store, llm: LLM, mode: str = "auto"):
        self.store = store
        self.clock = store.clock
        self.llm = llm
        self.forced_mode = mode if mode in ("native", "json") else None

    def mode(self) -> str:
        return self.forced_mode or self.store.setting("llm_mode") or "json"

    async def detect_mode(self) -> None:
        """Раз в неделю проверяет, умеет ли шлюз вызывать инструменты через tools. До проверки — JSON."""
        if self.forced_mode or not self.llm.enabled:
            return
        checked = self.store.setting("llm_mode_checked")
        if checked and self.clock.now() - parse_iso(checked) < timedelta(days=7):
            return
        try:
            native = await asyncio.to_thread(self.llm.supports_tools)
        except LLMError as exc:
            log.warning("проверка инструментов не прошла: %s", exc)
            return
        self.store.set_setting("llm_mode", "native" if native else "json")
        self.store.set_setting("llm_mode_checked", iso(self.clock.now()))
        log.info("режим инструментов: %s", "native" if native else "json")

    # --- контекст ---

    def context(self) -> str:
        now = self.clock.local_now()
        today = now.date()
        calendar = "; ".join(f"{ru.WEEKDAYS_SHORT[d.weekday()]} {d.isoformat()}" + (" — сегодня" if i == 0 else "")
                             for i, d in enumerate(today + timedelta(days=k) for k in range(14)))
        projects = "; ".join(r["name"] for r in self.store.projects()) or "нет"
        memory = "\n".join(f"[{r['id']}] {r['text']}" for r in self.store.memories()) or "пока ничего"
        tasks = self.store.open_tasks() + self.store.open_tasks("reminder")
        lines = [self._task_line(t) for t in tasks[:80]]
        if len(tasks) > 80:
            lines.append(f"…и ещё {len(tasks) - 80}, смотри list_tasks")
        done_today = "; ".join(f"«{t.title}»" for t in self.store.done_on(today)) or "пока ничего"
        counter_lines = "\n".join(f"c{cid} · {text}" for cid, text in counters.lines(self.store, today)) or "нет"
        focus = self.store.active_focus()
        if focus:
            steps = self.store.focus_steps(focus["id"])
            focus_text = (f"«{focus['title']}» (неделя с {focus['week']}), шаги:\n"
                          + ("\n".join(f"#{t.id} · {'сделан' if t.status == 'done' else 'открыт'} · {t.title}"
                                       for t in steps) or "шагов нет"))
        else:
            focus_text = "нет"
        journal = "\n".join(f"{r['day']}: {views.short(' '.join(r['text'].split()), 300)}"
                            for r in self.store.journal_recent(5)) or "пока пусто"
        done_week = self.store.done_count(today - timedelta(days=6), today)
        return (
            f"Сейчас: {ru.long_date(today)} {today.year}, {now:%H:%M} (Москва).\n"
            f"Календарь: {calendar}.\n"
            f"Утром в {self.store.setting('plan_time')} бот присылает карточку дня, в {self.store.setting('diary_time')} "
            "спрашивает для дневника. Больше ничего сам не шлёт, кроме напоминаний.\n"
            f"Проекты: {projects}.\n\n"
            f"Что ты знаешь о владельце:\n{memory}\n\n"
            f"Фокус недели: {focus_text}\n\n"
            f"Счётчики в карточке дня:\n{counter_lines}\n\n"
            f"Последние записи дневника:\n{journal}\n\n"
            "Открытые задачи (#номер · срок · проект · пометки · название):\n" + ("\n".join(lines) or "нет") + "\n\n"
            f"Сделано сегодня: {done_today}. За 7 дней сделано: {done_week}."
        )

    @staticmethod
    def _task_line(t: Task) -> str:
        due = (t.due_date or "без даты") + (f" {t.due_time}" if t.due_time else "")
        flags = []
        if t.is_main:
            flags.append("главное")
        if t.repeat:
            flags.append(f"повтор {t.repeat}")
        if t.kind == "reminder":
            flags.append("напоминание")
        if t.postponed >= 2:
            flags.append(f"переносилась {t.postponed} раз")
        notes = f" · заметка: {views.short(' '.join(t.notes.split()), 200)}" if t.notes.strip() else ""
        return f"#{t.id} · {due} · {t.project or 'без проекта'} · {', '.join(flags) or '—'} · {t.title}{notes}"

    def system_prompt(self, mode: str) -> str:
        prompt = PERSONA.format(remind_time=self.store.setting("remind_time")) + "\n\n" + self.context()
        if mode == "json":
            prompt += "\n" + JSON_RULES.format(tools=_tools_text())
        return prompt

    def history(self) -> list[dict]:
        return [{"role": r["role"], "content": r["content"]} for r in self.store.recent_chat(20)]

    # --- разговор ---

    async def respond(self, text: str, *, reply: str | None = None, image: str | None = None,
                      hint: str = "") -> Outcome:
        """reply — сообщение, на которое владелец ответил; image — картинка как data URL; hint — подсказка модели
        к этому сообщению, в историю не попадает."""
        out = Outcome()
        tools = Tools(self.store, out)
        mode = self.mode()
        said = (f"[Это ответ на сообщение: «{reply}»]\n" if reply else "") + text
        asked = (hint + "\n" if hint else "") + said
        content = asked if not image else [{"type": "text", "text": asked},
                                           {"type": "image_url", "image_url": {"url": image}}]
        messages = self.history() + [{"role": "user", "content": content}]
        try:
            for _ in range(6):
                system = self.system_prompt(mode)
                try:
                    reply = await asyncio.to_thread(self.llm.chat, system, messages,
                                                    TOOLS if mode == "native" else None)
                except LLMError as exc:
                    if mode == "native" and (exc.status == 400 or str(exc).startswith("400")):
                        log.warning("шлюз не принял tools (%s), перехожу на JSON", exc)
                        mode = "json"
                        self.store.set_setting("llm_mode", "json")
                        continue
                    raise
                if mode == "native":
                    if not reply.tool_calls:
                        out.reply = reply.text
                        break
                    messages.append(self._assistant_turn(reply))
                    calls = [(call, tools.run(call.name, call.args)) for call in reply.tool_calls]
                    for call, result in calls:
                        messages.append({"role": "tool", "tool_call_id": call.id,
                                         "content": json.dumps(result, ensure_ascii=False)})
                    names = [call.name for call, _ in calls]
                    if self._settled(names, [result for _, result in calls]) and (
                            reply.text.strip() or not NEEDS_WORDS & set(names)):
                        out.reply = reply.text  # всё записано: квитанции говорят сами, второй круг не нужен
                        break
                    continue
                data = extract_json(reply.text)
                if data is None:
                    out.reply = reply.text
                    break
                actions = [x for x in data.get("actions") or [] if isinstance(x, dict)]
                results = [{"tool": x.get("tool"), **tools.run(x.get("tool"), x.get("args") or {})} for x in actions]
                if actions and not self._settled([x.get("tool") for x in actions], results):
                    messages.append({"role": "assistant", "content": reply.text})
                    messages.append({"role": "user",
                                     "content": RESULTS.format(results=json.dumps(results, ensure_ascii=False))})
                    continue
                out.reply = str(data.get("reply") or "").strip()
                break
        except LLMError as exc:
            out.failed = str(exc)
        self.store.add_chat("user", said + (" [прислал картинку]" if image else ""))
        if out.failed:
            done = f" Успел: {'; '.join(out.notes)}." if out.notes else ""
            self.store.add_chat("assistant", f"[Сбой: нейросеть не ответила вовремя, просьба не выполнена.{done}]")
        else:
            note = f"\n[Изменения: {'; '.join(out.notes)}]" if out.notes else ""
            self.store.add_chat("assistant", (out.reply or "Готово.") + note)
        self.store.trim_chat()
        return out

    @staticmethod
    def _settled(names: list, results: list[dict]) -> bool:
        """Только записи, и все прошли: ответ готов без второго запроса к модели."""
        lookups = {"list_tasks", "search_journal"}
        return bool(names) and not lookups & set(names) and all(r.get("ok") for r in results)

    @staticmethod
    def _assistant_turn(reply: Reply) -> dict:
        raw = reply.raw or {}
        return {"role": "assistant", "content": raw.get("content") or "", "tool_calls": raw.get("tool_calls") or []}
