"""Карточка «Сегодня»: всё для неё собирает код, нейросеть пишет одну строчку заряда раз в день."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from . import counters, ru
from .counters import Counter
from .store import Store, Task

WRITER = (
    "Ты — «Личный Ассистент» владельца. Пишешь одну короткую заряжающую строку под его карточкой дня: "
    "энергично, по делу, на «ты». Опираешься только на его реальные дела из данных. Без пафоса, клише, "
    "цитат и пустого «ты справишься», не больше одного эмодзи. Не здороваешься, не выдумываешь дел, "
    "не повторяешь список. Только текст, без заголовков и списков."
)

MAX_OVERDUE = 5
MONDAY = 0


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


@dataclass
class DayData:
    today: date
    tasks: list[Task]               # на сегодня по порядку: со временем, главные, остальные
    overdue: list[Task]             # хвосты с прошлых дней
    done: list[Task]                # сделано сегодня
    tomorrow: list[Task]
    counters: list[Counter]
    focus_title: str | None = None
    focus_step: Task | None = None  # шаг на сегодня, если сегодня шаг ещё не сделан
    focus_step_done: bool = False   # шаг фокуса на сегодня уже закрыт
    focus_finished: bool = False    # все шаги сделаны
    focus_question: str | None = None  # "new" — фокуса нет, "continue" — фокус прошлой недели
    journal_today: bool = False
    done_yesterday: tuple[str, ...] = ()
    done_week: int = 0
    journal: tuple[str, ...] = ()   # последние записи дневника: «день: текст»

    @property
    def open_items(self) -> list[Task]:
        """Что показывать галочками: сегодняшнее, хвосты (не больше пяти) и шаг фокуса без даты."""
        items = self.tasks + self.overdue[:MAX_OVERDUE]
        if self.focus_step and all(t.id != self.focus_step.id for t in items):
            items.append(self.focus_step)
        return items

    def first(self) -> Task | None:
        return (self.tasks or ([self.focus_step] if self.focus_step else []) or self.overdue or [None])[0]


def collect(store: Store, today: date) -> DayData:
    due_today = store.due_on(today)
    late = store.overdue(today)
    timed = [t for t in due_today if t.due_time]
    main = [t for t in due_today + late if t.is_main and not t.due_time]
    rest = [t for t in due_today if not t.due_time and not t.is_main]
    done = store.done_on(today)
    yesterday = today - timedelta(days=1)
    data = DayData(
        today=today,
        tasks=timed + main + rest,
        overdue=[t for t in late if not t.is_main],
        done=done,
        tomorrow=store.due_on(today + timedelta(days=1)),
        counters=counters.views_for(store, today),
        journal_today=bool(store.journal_between(today, today)),
        done_yesterday=tuple(row["title"] for row in store.done_titles(yesterday, yesterday)),
        done_week=store.done_count(today - timedelta(days=6), today),
        journal=tuple(f"{row['day']}: {row['text']}" for row in store.journal_recent(3)),
    )
    focus = store.active_focus()
    if focus:
        data.focus_title = focus["title"]
        data.focus_step_done = any(t.focus_id == focus["id"] for t in done)
        step = store.next_focus_step(focus["id"])
        data.focus_finished = step is None
        if step and not data.focus_step_done:
            data.focus_step = step
    if today.weekday() == MONDAY:
        if focus is None:
            data.focus_question = "new"
        elif date.fromisoformat(focus["week"]) < week_start(today):
            data.focus_question = "continue"
    return data


def _titles(tasks) -> str:
    return "; ".join(f"«{t.title}»" for t in tasks) or "нет"


def plan_prompt(data: DayData, memories: list[str]) -> str:
    focus = (f"«{data.focus_title}», шаг на сегодня: «{data.focus_step.title}»" if data.focus_step
             else f"«{data.focus_title}»" if data.focus_title else "нет")
    return (
        f"Сегодня {ru.long_date(data.today)}.\n"
        f"Дела на сегодня: {_titles(data.tasks)}.\nХвосты с прошлых дней: {_titles(data.overdue)}.\n"
        f"Фокус недели: {focus}.\n"
        f"Счётчики: {'; '.join(c.plain for c in data.counters) or 'нет'}.\n"
        f"Завтра: {_titles(data.tomorrow)}.\n"
        f"Вчера сделано: {'; '.join(f'«{x}»' for x in data.done_yesterday) or 'ничего'}.\n"
        f"За 7 дней сделано: {data.done_week}.\n"
        f"Последние записи его дневника: {' | '.join(data.journal) or 'нет'}\n"
        f"Что известно о владельце: {' '.join(memories) or 'нет'}\n\n"
        "Напиши совет дня под карточкой: 1–2 коротких предложения, не длиннее 200 знаков. С чего начать и "
        "почему именно с этого. Если в дневнике видно, что он устал или ему тяжело, начни с лёгкого и "
        "поддержи; если на подъёме — подтолкни к главному."
    )


def plan_fallback(data: DayData) -> str:
    """Строка заряда без нейросети."""
    first = data.first()
    if first is None and data.done:
        return "Всё на сегодня закрыто 🔥 Можно выдохнуть."
    if first is None:
        return ""  # карточка и так говорит, что дел нет
    lead = f"Начни с «{first.title}»"
    if len(data.done_yesterday) >= 3:
        return f"Вчера закрыл {len(data.done_yesterday)} — темп отличный. {lead}."
    if len(data.overdue) >= 3:
        return f"{lead}, а из хвостов закрой самый быстрый — станет легче."
    return f"{lead}. Одно дело за раз."
