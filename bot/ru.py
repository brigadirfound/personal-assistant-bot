"""Даты, числа и длительности по-русски."""
from __future__ import annotations

from datetime import date

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря"]


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    n %= 10
    if n == 1:
        return one
    if 2 <= n <= 4:
        return few
    return many


def long_date(d: date) -> str:
    """понедельник, 5 октября"""
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS_GEN[d.month - 1]}"


def day_month(d: date, today: date) -> str:
    """25 декабря; 30 апреля 2027 — если год другой."""
    return f"{d.day} {MONTHS_GEN[d.month - 1]}" + (f" {d.year}" if d.year != today.year else "")


def in_days(d: date, today: date) -> str:
    """сегодня, завтра, через 38 дней, 3 дня назад."""
    delta = (d - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    if delta > 1:
        return f"через {delta} {plural(delta, 'день', 'дня', 'дней')}"
    return f"{-delta} {plural(-delta, 'день', 'дня', 'дней')} назад"


def short_date(d: date, today: date) -> str:
    """сегодня, завтра, вчера, пн 5.10 или 5.10.2027 для другого года."""
    delta = (d - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    if delta == -1:
        return "вчера"
    text = f"{WEEKDAYS_SHORT[d.weekday()]} {d.day}.{d.month:02d}"
    if d.year != today.year:
        text += f".{d.year}"
    return text


def due_text(due_date: str | None, due_time: str | None, today: date) -> str:
    """сегодня в 15:00, пн 5.10, 15:00 или «без даты»."""
    if not due_date:
        return "без даты"
    d = date.fromisoformat(due_date)
    text = short_date(d, today)
    if due_time:
        text += f" в {due_time}" if abs((d - today).days) <= 1 else f", {due_time}"
    return text


def duration(minutes: int) -> str:
    """15 мин, 1 час, 2 дня, 1 неделя."""
    if minutes < 60:
        return f"{minutes} мин"
    if minutes < 1440:
        hours, rest = divmod(minutes, 60)
        text = f"{hours} {plural(hours, 'час', 'часа', 'часов')}"
        return text + (f" {rest} мин" if rest else "")
    if minutes % 10080 == 0:
        weeks = minutes // 10080
        return f"{weeks} {plural(weeks, 'неделю', 'недели', 'недель')}"
    days, rest = divmod(minutes, 1440)
    text = f"{days} {plural(days, 'день', 'дня', 'дней')}"
    return text + (f" {rest // 60} ч" if rest >= 60 else "")


def cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text
