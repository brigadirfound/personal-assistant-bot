"""Время. В базе всё в UTC, считается и показывается по часовому поясу владельца."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# Москва живёт без перехода на летнее время с 2014 года. Где нет базы часовых поясов
# (Windows без пакета tzdata), хватает фиксированного смещения.
_FIXED_HOURS = {"Europe/Moscow": 3, "MSK": 3}


def get_tz(name: str) -> tzinfo:
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    if name in _FIXED_HOURS:
        return timezone(timedelta(hours=_FIXED_HOURS[name]), name)
    raise ValueError(f"Неизвестный часовой пояс: {name}")


def iso(dt: datetime) -> str:
    """UTC строкой, которая сортируется как время: 2026-10-05T06:30:00Z."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def parse_time(s: str) -> time:
    hours, minutes = s.split(":")
    return time(int(hours), int(minutes))


class Clock:
    def __init__(self, tz: tzinfo, now_fn=None):
        self.tz = tz
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def now(self) -> datetime:
        """Сейчас в UTC."""
        return self._now_fn().astimezone(timezone.utc)

    def local_now(self) -> datetime:
        return self.now().astimezone(self.tz)

    def today(self) -> date:
        return self.local_now().date()

    def local(self, dt: datetime) -> datetime:
        return dt.astimezone(self.tz)

    def at(self, day: date, moment: time) -> datetime:
        """Местные дата и время → UTC."""
        return datetime.combine(day, moment, tzinfo=self.tz).astimezone(timezone.utc)
