"""Повторы задач: короткие правила, которые нейросети легко писать, а коду проверять.

daily · weekdays · weekly:mon,thu · monthly:15 · monthly:last · every:3d · yearly:03-15
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

from .ru import MONTHS_GEN, WEEKDAYS_SHORT, plural

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_PLURAL_DAYS = ["понедельникам", "вторникам", "средам", "четвергам", "пятницам", "субботам", "воскресеньям"]


class RuleError(ValueError):
    pass


def normalize(rule: str) -> str:
    """Проверяет правило и приводит его к одному виду. Иначе RuleError."""
    r = (rule or "").strip().lower().replace(" ", "")
    if r in ("daily", "weekdays"):
        return r
    kind, _, arg = r.partition(":")
    if kind == "weekly":
        days = [d for d in arg.split(",") if d]
        if not days or any(d not in DAYS for d in days):
            raise RuleError(f"weekly ждёт дни mon..sun, а пришло «{rule}»")
        return "weekly:" + ",".join(sorted(set(days), key=DAYS.get))
    if kind == "monthly":
        if arg == "last":
            return "monthly:last"
        if arg.isdigit() and 1 <= int(arg) <= 31:
            return f"monthly:{int(arg)}"
        raise RuleError(f"monthly ждёт число 1..31 или last, а пришло «{rule}»")
    if kind == "every":
        unit = arg[-1:]
        count = arg[:-1]
        if count.isdigit() and unit in ("d", "w"):
            days = int(count) * (7 if unit == "w" else 1)
            if 1 <= days <= 366:
                return f"every:{days}d"
        raise RuleError(f"every ждёт вид 3d или 2w, а пришло «{rule}»")
    if kind == "yearly":
        try:
            month, day = (int(x) for x in arg.split("-"))
            date(2024, month, day)  # високосный год пропускает 29 февраля
        except (ValueError, TypeError):
            raise RuleError(f"yearly ждёт вид MM-DD, а пришло «{rule}»") from None
        return f"yearly:{month:02d}-{day:02d}"
    raise RuleError(f"Непонятный повтор «{rule}»")


def _last_day(d: date) -> int:
    return calendar.monthrange(d.year, d.month)[1]


def _matches(rule: str, d: date) -> bool:
    if rule == "daily":
        return True
    if rule == "weekdays":
        return d.weekday() < 5
    kind, _, arg = rule.partition(":")
    if kind == "weekly":
        return d.weekday() in {DAYS[x] for x in arg.split(",")}
    if kind == "monthly":
        last = _last_day(d)
        return d.day == last if arg == "last" else d.day == min(int(arg), last)
    if kind == "yearly":
        month, day = (int(x) for x in arg.split("-"))
        if month == 2 and day == 29 and not calendar.isleap(d.year):
            day = 28
        return (d.month, d.day) == (month, day)
    return False


def next_date(rule: str, after: date, anchor: date | None = None) -> date:
    """Ближайшая дата строго после `after`. От `anchor` отсчитываются правила every:Nd."""
    r = normalize(rule)
    if r.startswith("every:"):
        step = int(r[6:-1])
        start = anchor or after
        if start > after:
            return start
        return start + timedelta(days=((after - start).days // step + 1) * step)
    d = after + timedelta(days=1)
    for _ in range(366 * 8):
        if _matches(r, d):
            return d
        d += timedelta(days=1)
    raise RuleError(f"Не нашёл следующую дату для «{rule}»")


def first_date(rule: str, today: date) -> date:
    """Первая дата не раньше сегодняшней."""
    return next_date(rule, today - timedelta(days=1), anchor=today)


def habit_schedule(rule: str | None) -> str:
    """График привычки: daily, weekdays, weekly:mon,wed или times:3 — столько раз в неделю, в любые дни."""
    r = (rule or "daily").strip().lower().replace(" ", "")
    if r.startswith("times:"):
        count = r[6:]
        if count.isdigit() and 1 <= int(count) <= 7:
            return f"times:{int(count)}"
        raise RuleError(f"times ждёт число от 1 до 7, а пришло «{rule}»")
    r = normalize(r)
    if r in ("daily", "weekdays") or r.startswith("weekly:"):
        return r
    raise RuleError("привычке подходит daily, weekdays, weekly:mon,wed или times:3")


def habit_on(rule: str, day: date) -> bool:
    """Стоит ли привычка в графике на этот день. Для times:N подходит любой день."""
    return rule.startswith("times:") or _matches(rule, day)


def habit_week_target(rule: str) -> int:
    if rule.startswith("times:"):
        return int(rule[6:])
    if rule == "daily":
        return 7
    if rule == "weekdays":
        return 5
    return len(rule.partition(":")[2].split(","))


def habit_describe(rule: str) -> str:
    if rule.startswith("times:"):
        count = int(rule[6:])
        return f"{count} {plural(count, 'раз', 'раза', 'раз')} в неделю"
    return describe(rule)


def describe(rule: str) -> str:
    r = normalize(rule)
    if r == "daily":
        return "каждый день"
    if r == "weekdays":
        return "по будням"
    kind, _, arg = r.partition(":")
    if kind == "weekly":
        days = [DAYS[x] for x in arg.split(",")]
        if len(days) == 1:
            return "по " + _PLURAL_DAYS[days[0]]
        return "по " + ", ".join(WEEKDAYS_SHORT[d] for d in days)
    if kind == "monthly":
        return "в последний день месяца" if arg == "last" else f"каждое {arg}-е число"
    if kind == "every":
        days = int(arg[:-1])
        if days % 7 == 0:
            weeks = days // 7
            return "каждую неделю" if weeks == 1 else f"каждые {weeks} нед."
        return "через день" if days == 2 else f"каждые {days} дн."
    month, day = (int(x) for x in arg.split("-"))
    return f"каждый год {day} {MONTHS_GEN[month - 1]}"
