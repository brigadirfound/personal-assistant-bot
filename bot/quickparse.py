"""Дата и время из обычной фразы без нейросети. Запасной путь, когда шлюз молчит."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta


@dataclass
class Parsed:
    title: str
    date: str | None = None
    time: str | None = None


_WEEKDAYS = {"понедельник": 0, "пн": 0, "вторник": 1, "вт": 1, "среду": 2, "среда": 2, "ср": 2,
             "четверг": 3, "чт": 3, "пятницу": 4, "пятница": 4, "пт": 4, "субботу": 5, "суббота": 5, "сб": 5,
             "воскресенье": 6, "вс": 6}
_MONTH_WORDS = (r"(?:январ\w*|феврал\w*|март\w*|апрел\w*|ма[йя]|июн\w*|июл\w*|август\w*|сентябр\w*|"
                r"октябр\w*|ноябр\w*|декабр\w*|янв|фев|мар|апр|авг|сент|сен|окт|нояб|ноя|дек)")
_PREP = r"(?:(?:в|во|на|к|до)\s+)?"
_FILLER = re.compile(r"^(?:напомни(?:ть)?|напоминание|не\s+забыть|не\s+забудь|надо|нужно|мне|пожалуйста|плиз)"
                     r"(?![\w-])[\s,:—-]*", re.I)


def _month(word: str) -> int:
    word = word.lower()
    if word.startswith("ма") and not word.startswith("мар"):
        return 5
    stems = ["янв", "фев", "мар", "апр", "", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    for number, stem in enumerate(stems, 1):
        if stem and word.startswith(stem):
            return number
    raise ValueError(word)


def parse(text: str, now: datetime) -> Parsed:
    """Разбирает «завтра в 15 созвон с клиентом». now — местное время владельца."""
    source = text.strip()
    low = source.lower().replace("ё", "е")
    today = now.date()
    spans: list[tuple[int, int]] = []
    found: dict[str, object] = {}

    def grab(pattern: str, handler) -> None:
        for match in re.finditer(pattern, low):
            if any(start < match.end() and match.start() < end for start, end in spans):
                continue
            if handler(match) is not False:
                spans.append(match.span())
                return

    def relative(m):
        count = int(m.group(1)) if m.group(1) else 1
        unit = m.group(2)
        if unit.startswith("полчас"):
            delta = timedelta(minutes=30)
        elif unit.startswith("мин"):
            delta = timedelta(minutes=count)
        elif unit.startswith("час") or unit == "ч":
            delta = timedelta(hours=count)
        elif unit.startswith("нед"):
            found["day"] = today + timedelta(weeks=count)
            return None
        else:
            found["day"] = today + timedelta(days=count)
            return None
        target = now + delta
        found["day"], found["time"] = target.date(), target.time().replace(second=0, microsecond=0, tzinfo=None)
        return None

    def day_word(m):
        found["day"] = today + timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[m.group(1)])

    def weekday(m):
        ahead = (_WEEKDAYS[m.group(1)] - today.weekday()) % 7 or 7
        found["day"] = today + timedelta(days=ahead)

    def month_date(m):
        try:
            candidate = date(today.year, _month(m.group(2)), int(m.group(1)))
            found["day"] = candidate if candidate >= today else candidate.replace(year=today.year + 1)
        except ValueError:
            return False

    def day_of_month(m):
        number = int(m.group(1))
        year, month = today.year, today.month
        for _ in range(3):
            try:
                candidate = date(year, month, number)
                if candidate >= today:
                    found["day"] = candidate
                    return None
            except ValueError:
                pass
            month += 1
            if month == 13:
                year, month = year + 1, 1
        return False

    def clock(m):
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        part = m.group(3) if m.lastindex and m.lastindex >= 3 else None
        if part in ("дня", "вечера") and hour < 12:
            hour += 12
        elif part in ("ночи", "утра") and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return False
        found["time"] = time(hour, minute)

    def numeric_date(m):
        try:
            day, month = int(m.group(1)), int(m.group(2))
            if m.group(3):
                year = int(m.group(3))
                found["day"] = date(year + 2000 if year < 100 else year, month, day)
            else:
                candidate = date(today.year, month, day)
                found["day"] = candidate if candidate >= today else candidate.replace(year=today.year + 1)
        except ValueError:
            return False

    grab(r"\bчерез\s+(?:(\d+)\s*)?(полчаса|минут[уы]?|мин|час(?:а|ов)?|ч|дн(?:я|ей)|день|недел[июь]|нед)\b", relative)
    grab(r"\b(послезавтра|сегодня|завтра)\b", day_word)
    grab(r"\b(?:в|во|на)\s+(понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье|пн|вт|ср|чт|пт|сб|вс)\b",
         weekday)
    grab(r"\b" + _PREP + r"(\d{1,2})\s+(" + _MONTH_WORDS + r")\.?(?!\w)", month_date)
    grab(r"\b" + _PREP + r"(\d{1,2})(?:-?го|\s+числа)\b", day_of_month)
    grab(r"\b(?:в|к)\s+(\d{1,2})(?:[:.](\d{2}))?(?:\s*(?:час(?:а|ов)?|ч)\b)?(?:\s+(утра|дня|вечера|ночи))?"
         r"(?!\s*(?:\d|мин|раз|руб|₽|%|числ|-го|человек|шт|" + _MONTH_WORDS + r"))", clock)
    grab(r"\bна\s+(\d{1,2})[:.](\d{2})\b", clock)
    grab(r"(?<![\d.:])(\d{1,2}):(\d{2})(?![\d:])", clock)
    grab(r"(?:\b(?:на|к|до)\s+)?(?<![\d.:/])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?![\d.:/])", numeric_date)

    day = found.get("day")
    moment = found.get("time")
    if moment and not day:
        day = today if moment > now.time().replace(tzinfo=None) else today + timedelta(days=1)

    pieces, last = [], 0
    for start, end in sorted(spans):
        pieces.append(source[last:start])
        last = end
    pieces.append(source[last:])
    title = " ".join(" ".join(pieces).split())
    for _ in range(3):
        title = _FILLER.sub("", title).strip()
    title = title.strip(" ,.;:—-") or source
    return Parsed(title[:1].upper() + title[1:],
                  day.isoformat() if day else None,
                  moment.strftime("%H:%M") if moment else None)
