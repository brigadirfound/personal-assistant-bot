"""Счётчики в карточке «Сегодня».

since — дней с даты («🍰 Без сахара: 20 дней · с 14 сентября»), until — до даты («🏖 До отпуска:
30 апреля 2027 · через 164 дня»), sum — сколько осталось заплатить по открытым задачам со словом в
названии («💳 Кредит: осталось 150 000 ₽», ниже — ближайший платёж с датой). Отметил платёж —
сумма уменьшилась сама.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from . import ru
from .store import Store

_AMOUNT = re.compile(r"(\d[\d\s  ]*(?:[.,]\d+)?)\s*(тыс\.?|т\.р\.?|к(?![а-яё])|₽|руб|р\.)", re.I)


def amount_of(title: str) -> int | None:
    """Сумма в рублях из названия: «30 000 ₽», «30к», «20 тыс.»."""
    match = _AMOUNT.search(title or "")
    if not match:
        return None
    digits = re.sub(r"[\s  ]", "", match.group(1)).replace(",", ".")
    try:
        value = float(digits)
    except ValueError:
        return None
    if match.group(2).lower().startswith(("тыс", "т.р", "к")):
        value *= 1000
    return int(round(value))


def money(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₽"


@dataclass
class Counter:
    id: int
    emoji: str
    title: str
    value: str        # главное: «20 дней», «30 апреля 2027 · через 164 дня», «осталось 150 000 ₽»
    detail: str = ""  # второй строкой: ближайший платёж

    @property
    def plain(self) -> str:
        head = f"{self.emoji} {self.title}: {self.value}".strip()
        return head + (f" — {self.detail}" if self.detail else "")


def view(store: Store, row, today: date) -> Counter:
    counter = Counter(row["id"], row["emoji"] or "", ru.cap(row["title"]), "")
    if row["kind"] == "since":
        start = date.fromisoformat(row["day"]) if row["day"] else today
        days = max(0, (today - start).days)
        counter.value = f"{days} {ru.plural(days, 'день', 'дня', 'дней')} · с {ru.day_month(start, today)}"
    elif row["kind"] == "until":
        if not row["day"]:
            counter.value = "дата не задана"
        else:
            day = date.fromisoformat(row["day"])
            counter.value = f"{ru.day_month(day, today)} · {ru.in_days(day, today)}"
    else:
        tasks = [t for t in store.tasks_matching(row["keyword"] or row["title"]) if amount_of(t.title)]
        if not tasks:
            counter.value = "всё закрыто 🎉"
        else:
            counter.value = f"осталось {money(sum(amount_of(t.title) for t in tasks))}"
            dated = sorted((t for t in tasks if t.due), key=lambda t: t.due)
            if dated:
                nearest = dated[0]
                counter.detail = (f"следующий платёж {money(amount_of(nearest.title))} — "
                                  f"{ru.day_month(nearest.due, today)}, {ru.in_days(nearest.due, today)}")
    return counter


def views_for(store: Store, today: date) -> list[Counter]:
    return [view(store, row, today) for row in store.counters()]


def line(store: Store, row, today: date) -> str:
    """Одной строкой, без разметки: для подтверждений и подсказки модели."""
    return view(store, row, today).plain


def lines(store: Store, today: date) -> list[tuple[int, str]]:
    return [(c.id, c.plain) for c in views_for(store, today)]
