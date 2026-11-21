"""SQLite: задачи, напоминания, журнал дел, память, настройки. Вся база в одном файле."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from . import recurrence
from .clock import Clock, iso, parse_iso, parse_time

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    emoji TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('task', 'reminder')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'dropped')),
    due_date TEXT,
    due_time TEXT,
    repeat TEXT,
    remind_offsets TEXT NOT NULL DEFAULT '[]',
    is_main INTEGER NOT NULL DEFAULT 0,
    postponed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS tasks_by_due ON tasks (status, due_date);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    fire_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent', 'cancelled')),
    snooze INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT,
    message_id INTEGER
);
CREATE INDEX IF NOT EXISTS reminders_by_time ON reminders (status, fire_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    day TEXT NOT NULL,
    at TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_by_day ON events (day, kind);
CREATE TABLE IF NOT EXISTS memory (id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY, role TEXT NOT NULL, content TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS days (day TEXT PRIMARY KEY, plan_sent_at TEXT, review_sent_at TEXT);
CREATE TABLE IF NOT EXISTS pending (
    id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS habits (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    schedule TEXT NOT NULL DEFAULT 'daily',
    remind_time TEXT,
    created_at TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS habit_log (
    habit_id INTEGER NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('done', 'skip')),
    PRIMARY KEY (habit_id, day)
);
CREATE TABLE IF NOT EXISTS habit_pings (habit_id INTEGER NOT NULL, day TEXT NOT NULL, PRIMARY KEY (habit_id, day));
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT '',
    start_value REAL NOT NULL DEFAULT 0,
    target_value REAL,
    current_value REAL NOT NULL DEFAULT 0,
    due_date TEXT,
    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'dropped')),
    created_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE TABLE IF NOT EXISTS goal_log (
    id INTEGER PRIMARY KEY,
    goal_id INTEGER NOT NULL REFERENCES goals(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    at TEXT NOT NULL,
    value REAL NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
"""
SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS counters (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    emoji TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('since', 'until', 'sum')),
    day TEXT,
    keyword TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    at TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_by_day ON journal (day);
CREATE TABLE IF NOT EXISTS focus (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    week TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'dropped')),
    created_at TEXT NOT NULL,
    closed_at TEXT
);
"""
SCHEMA_VERSION = 3

# Ночная запись до этого часа относится к прошедшему дню: смена у владельца до 01:00.
DAY_ROLLOVER_HOUR = 5

DEFAULTS = {"plan_time": "09:30", "review_time": "21:30", "remind_time": "10:00", "week_time": "20:00",
            "diary_time": "01:15"}

# Маркер «не трогать поле» для move_task.
KEEP = object()

_ALIASES = {"впн": "vpn"}


def _norm(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    return re.sub(r"\s+", " ", re.sub(r"[«»\"'.,!?:;()]", " ", text)).strip()


def _stems(text: str) -> set[str]:
    return {w[:4] for w in _norm(text).split() if len(w) >= 3}


@dataclass
class Task:
    id: int
    title: str
    notes: str
    project_id: int | None
    project: str | None
    emoji: str
    kind: str
    status: str
    due_date: str | None
    due_time: str | None
    repeat: str | None
    remind_offsets: list[int]
    is_main: bool
    postponed: int
    created_at: str
    closed_at: str | None
    goal_id: int | None = None
    focus_id: int | None = None

    @property
    def due(self) -> date | None:
        return date.fromisoformat(self.due_date) if self.due_date else None

    @classmethod
    def from_row(cls, row) -> "Task":
        return cls(
            id=row["id"], title=row["title"], notes=row["notes"], project_id=row["project_id"],
            project=row["project"], emoji=row["emoji"] or "", kind=row["kind"], status=row["status"],
            due_date=row["due_date"], due_time=row["due_time"], repeat=row["repeat"],
            remind_offsets=json.loads(row["remind_offsets"] or "[]"), is_main=bool(row["is_main"]),
            postponed=row["postponed"], created_at=row["created_at"], closed_at=row["closed_at"],
            goal_id=row["goal_id"], focus_id=row["focus_id"],
        )


class Store:
    _SELECT = ("SELECT t.*, p.name AS project, p.emoji AS emoji FROM tasks t "
               "LEFT JOIN projects p ON p.id = t.project_id")
    _ORDER = " ORDER BY t.due_date IS NULL, t.due_date, t.due_time IS NULL, t.due_time, t.is_main DESC, t.id"
    _FIELDS = {"title", "notes", "project_id", "kind", "due_date", "due_time", "repeat", "remind_offsets", "is_main",
               "goal_id", "focus_id"}

    def __init__(self, path: str | Path, clock: Clock):
        self.clock = clock
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA busy_timeout = 5000")
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode = WAL")
        existed = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone()
        self.db.executescript(SCHEMA)
        self.is_new = existed is None
        self._migrate()

    def _migrate(self) -> None:
        """Старые базы догоняют схему: v2 — привычки и цели, v3 — счётчики, дневник, фокус. Данные не трогаются."""
        version = 0 if self.is_new else int(self.setting("schema", "1") or 1)
        if version < 2:
            self.db.executescript(SCHEMA_V2)
            self._add_column("tasks", "goal_id", "INTEGER REFERENCES goals(id) ON DELETE SET NULL")
            self._add_column("days", "week_sent_at", "TEXT")
        if version < 3:
            self.db.executescript(SCHEMA_V3)
            self._add_column("tasks", "focus_id", "INTEGER REFERENCES focus(id) ON DELETE SET NULL")
            self._add_column("days", "diary_sent_at", "TEXT")
        if version < SCHEMA_VERSION:
            self.set_setting("schema", SCHEMA_VERSION)

    def _add_column(self, table: str, column: str, declaration: str) -> None:
        if column not in {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self):
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- настройки ---------------------------------------------------------

    def setting(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else DEFAULTS.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))

    def alert_due(self, kind: str, every: timedelta) -> bool:
        """Не чаще одного предупреждения одного вида за `every`."""
        key = "alert:" + kind
        last = self.setting(key)
        now = self.clock.now()
        if last and now - parse_iso(last) < every:
            return False
        self.set_setting(key, iso(now))
        return True

    # --- проекты -----------------------------------------------------------

    def ensure_projects(self, items: list[tuple[str, str]]) -> None:
        for position, (name, emoji) in enumerate(items):
            self.db.execute("INSERT OR IGNORE INTO projects (name, emoji, position) VALUES (?, ?, ?)",
                            (name, emoji, position))

    def projects(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM projects WHERE archived = 0 ORDER BY position, id").fetchall()

    def find_project(self, name: str) -> sqlite3.Row | None:
        query = _norm(name)
        query = _ALIASES.get(query, query)
        if not query:
            return None
        rows = self.projects()
        for row in rows:
            if _norm(row["name"]) == query:
                return row
        wanted = _stems(query)
        hits = [row for row in rows if wanted & _stems(row["name"])]
        return hits[0] if len(hits) == 1 else None

    # --- задачи ------------------------------------------------------------

    def task(self, task_id: int) -> Task | None:
        row = self.db.execute(self._SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
        return Task.from_row(row) if row else None

    def _tasks(self, where: str, params=(), order: str | None = None) -> list[Task]:
        rows = self.db.execute(self._SELECT + " WHERE " + where + (order or self._ORDER), params)
        return [Task.from_row(r) for r in rows]

    def find_open_by_title(self, title: str, due_date=KEEP) -> Task | None:
        """Открытая задача с таким же названием; с due_date — ещё и на ту же дату (ежемесячные платежи не дубли)."""
        wanted = _norm(title)
        for task in self.open_tasks() + self.open_tasks("reminder"):
            if _norm(task.title) == wanted and (due_date is KEEP or task.due_date == due_date):
                return task
        return None

    def add_task(self, title: str, *, project_id: int | None = None, kind: str = "task",
                 due_date: str | None = None, due_time: str | None = None, repeat: str | None = None,
                 remind_offsets: list[int] | None = None, is_main: bool = False, notes: str = "",
                 goal_id: int | None = None, focus_id: int | None = None) -> Task:
        if repeat:
            repeat = recurrence.normalize(repeat)
            if not due_date:
                due_date = recurrence.first_date(repeat, self.clock.today()).isoformat()
        if remind_offsets is None:
            remind_offsets = [0] if (due_time or kind == "reminder") else []
        offsets = json.dumps(sorted({int(x) for x in remind_offsets}, reverse=True))
        now = self._now()
        with self.tx():
            cursor = self.db.execute(
                "INSERT INTO tasks (title, notes, project_id, kind, due_date, due_time, repeat, remind_offsets, "
                "is_main, created_at, updated_at, goal_id, focus_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (title.strip(), notes or "", project_id, kind, due_date, due_time, repeat, offsets,
                 int(bool(is_main)), now, now, goal_id, focus_id))
            task = self.task(cursor.lastrowid)
            self._log(task, "created")
            self._sync(task)
        return self.task(task.id)

    def update_task(self, task_id: int, **fields) -> Task:
        unknown = set(fields) - self._FIELDS
        if unknown:
            raise ValueError(f"нельзя менять {', '.join(sorted(unknown))}")
        task = self.task(task_id)
        if task is None:
            raise KeyError(task_id)
        if fields.get("repeat"):
            fields["repeat"] = recurrence.normalize(fields["repeat"])
            if not fields.get("due_date", task.due_date):
                fields["due_date"] = recurrence.first_date(fields["repeat"], self.clock.today()).isoformat()
        if "remind_offsets" in fields:
            fields["remind_offsets"] = sorted({int(x) for x in fields["remind_offsets"] or []}, reverse=True)
        elif "due_time" in fields and task.kind == "task":
            # Появилось время — напомнить ровно в него; время убрали — молчаливый пинг в 10:00 не нужен.
            if fields["due_time"] and not task.due_time and not task.remind_offsets:
                fields["remind_offsets"] = [0]
            elif not fields["due_time"] and task.due_time and task.remind_offsets == [0]:
                fields["remind_offsets"] = []
        if "remind_offsets" in fields:
            fields["remind_offsets"] = json.dumps(fields["remind_offsets"])
        if "is_main" in fields:
            fields["is_main"] = int(bool(fields["is_main"]))
        if "title" in fields:
            fields["title"] = fields["title"].strip()
        assignments = ", ".join(f"{key} = ?" for key in fields)
        with self.tx():
            self.db.execute(f"UPDATE tasks SET {assignments}, updated_at = ? WHERE id = ?",
                            (*fields.values(), self._now(), task_id))
            if fields.keys() & {"due_date", "due_time", "remind_offsets", "repeat", "kind"}:
                self._sync(self.task(task_id))
        return self.task(task_id)

    def move_task(self, task_id: int, due_date: str | None, due_time=KEEP, postpone: bool = False) -> Task:
        task = self.task(task_id)
        fields = {"due_date": due_date}
        if due_time is not KEEP:
            fields["due_time"] = due_time
        elif not due_date:
            fields["due_time"] = None
        with self.tx():
            if postpone:
                self.db.execute("UPDATE tasks SET postponed = postponed + 1 WHERE id = ?", (task_id,))
                self._log(task, "postponed", {"from": task.due_date, "to": due_date})
            self.update_task(task_id, **fields)
        return self.task(task_id)

    def complete_task(self, task_id: int) -> tuple[Task | None, date | None]:
        """Отметить сделанной. Повторяющаяся переезжает на следующую дату: (задача, эта дата)."""
        task = self.task(task_id)
        if task is None or task.status != "open":
            return task, None
        today = self.clock.today()
        now = self._now()
        with self.tx():
            self._log(task, "done", {"prev_due": task.due_date})
            if task.repeat:
                base = task.due or today
                following = recurrence.next_date(task.repeat, after=max(today, base), anchor=base)
                self.db.execute("UPDATE tasks SET due_date = ?, postponed = 0, updated_at = ? WHERE id = ?",
                                (following.isoformat(), now, task_id))
                self._sync(self.task(task_id))
                return self.task(task_id), following
            self.db.execute("UPDATE tasks SET status = 'done', closed_at = ?, updated_at = ? WHERE id = ?",
                            (now, now, task_id))
            self._cancel_reminders(task_id)
        return self.task(task_id), None

    def reopen_task(self, task_id: int) -> Task | None:
        task = self.task(task_id)
        if task is None:
            return None
        now = self._now()
        with self.tx():
            if task.status != "open":
                self.db.execute("UPDATE tasks SET status = 'open', closed_at = NULL, updated_at = ? WHERE id = ?",
                                (now, task_id))
                self._log(task, "reopened")
            elif task.repeat:
                last = self.db.execute("SELECT kind, payload FROM events WHERE task_id = ? AND kind IN "
                                       "('done', 'reopened') ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
                if last and last["kind"] == "done":
                    previous = json.loads(last["payload"]).get("prev_due")
                    self.db.execute("UPDATE tasks SET due_date = ?, updated_at = ? WHERE id = ?",
                                    (previous, now, task_id))
                    self._log(task, "reopened")
            self._sync(self.task(task_id))
        return self.task(task_id)

    def drop_task(self, task_id: int) -> Task | None:
        task = self.task(task_id)
        if task is None or task.status != "open":
            return task
        now = self._now()
        with self.tx():
            self.db.execute("UPDATE tasks SET status = 'dropped', closed_at = ?, updated_at = ? WHERE id = ?",
                            (now, now, task_id))
            self._cancel_reminders(task_id)
            self._log(task, "dropped")
        return self.task(task_id)

    def open_tasks(self, kind: str = "task") -> list[Task]:
        return self._tasks("t.status = 'open' AND t.kind = ?", (kind,))

    def due_on(self, day: date) -> list[Task]:
        return self._tasks("t.status = 'open' AND t.kind = 'task' AND t.due_date = ?", (day.isoformat(),))

    def overdue(self, today: date) -> list[Task]:
        return self._tasks("t.status = 'open' AND t.kind = 'task' AND t.due_date < ?", (today.isoformat(),))

    def between(self, start: date, end: date) -> list[Task]:
        return self._tasks("t.status = 'open' AND t.kind = 'task' AND t.due_date BETWEEN ? AND ?",
                           (start.isoformat(), end.isoformat()))

    def undated(self) -> list[Task]:
        return self._tasks("t.status = 'open' AND t.kind = 'task' AND t.due_date IS NULL", order=" ORDER BY t.id")

    def done_ids(self, day: date) -> list[int]:
        """Сделанное за день, с учётом того, что галочку могли снять."""
        state: dict[int, str] = {}
        for row in self.db.execute("SELECT task_id, kind FROM events WHERE day = ? AND kind IN ('done', 'reopened') "
                                   "AND task_id IS NOT NULL ORDER BY id", (day.isoformat(),)):
            state[row["task_id"]] = row["kind"]
        return [task_id for task_id, kind in state.items() if kind == "done"]

    def done_on(self, day: date) -> list[Task]:
        return [task for task in (self.task(i) for i in self.done_ids(day)) if task]

    def done_count(self, start: date, end: date) -> int:
        row = self.db.execute(
            "SELECT SUM(kind = 'done') - SUM(kind = 'reopened') FROM events "
            "WHERE day BETWEEN ? AND ? AND kind IN ('done', 'reopened')", (start.isoformat(), end.isoformat())).fetchone()
        return max(0, row[0] or 0)

    def done_titles(self, start: date, end: date) -> list[sqlite3.Row]:
        return self.db.execute("SELECT day, title FROM events WHERE kind = 'done' AND day BETWEEN ? AND ? ORDER BY id",
                               (start.isoformat(), end.isoformat())).fetchall()

    def _log(self, task: Task, kind: str, payload: dict | None = None) -> None:
        self.db.execute("INSERT INTO events (task_id, kind, day, at, title, payload) VALUES (?, ?, ?, ?, ?, ?)",
                        (task.id, kind, self.clock.today().isoformat(), self._now(), task.title,
                         json.dumps(payload or {}, ensure_ascii=False)))

    # --- напоминания -------------------------------------------------------

    def _cancel_reminders(self, task_id: int) -> None:
        self.db.execute("UPDATE reminders SET status = 'cancelled' WHERE task_id = ? AND status = 'pending'", (task_id,))

    def due_moment(self, task: Task) -> datetime | None:
        """Срок задачи как момент времени: дата плюс время или час напоминаний для задач без времени."""
        if not task.due_date:
            return None
        return self.clock.at(task.due, parse_time(task.due_time or self.setting("remind_time")))

    def _sync(self, task: Task) -> None:
        """Пересобирает будущие напоминания задачи по её сроку и смещениям.

        Повторяющееся напоминание, у которого на текущую дату всё уже прошло, переезжает на ближайшую дату
        повтора. Иначе оно не сработает ни разу и застрянет в прошлом: так «Провести оплаты» в 01:00,
        заведённое днём 29.10, молчало 18 дней.
        """
        self._cancel_reminders(task.id)
        if task.status != "open" or not task.due_date or not task.remind_offsets:
            return
        now = self.clock.now()
        fires = self._future_fires(task, now)
        if not fires and task.kind == "reminder" and task.repeat:
            for _ in range(800):
                following = recurrence.next_date(task.repeat, after=task.due, anchor=task.due)
                self.db.execute("UPDATE tasks SET due_date = ? WHERE id = ?", (following.isoformat(), task.id))
                task = self.task(task.id)
                fires = self._future_fires(task, now)
                if fires:
                    break
        for fire in fires:
            self.db.execute("INSERT INTO reminders (task_id, fire_at) VALUES (?, ?)", (task.id, iso(fire)))

    def _future_fires(self, task: Task, now: datetime) -> list[datetime]:
        base = self.due_moment(task)
        return [fire for fire in (base - timedelta(minutes=offset) for offset in task.remind_offsets) if fire > now]

    def heal_reminders(self) -> list[Task]:
        """Повторяющиеся напоминания без единого будущего срабатывания — пересобрать. Возвращает починенные."""
        rows = self.db.execute(
            "SELECT t.id FROM tasks t WHERE t.status = 'open' AND t.kind = 'reminder' AND t.repeat IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM reminders r WHERE r.task_id = t.id AND r.status = 'pending')").fetchall()
        healed = []
        for row in rows:
            with self.tx():
                self._sync(self.task(row["id"]))
            healed.append(self.task(row["id"]))
        return healed

    def pending_reminders(self, task_id: int) -> list[datetime]:
        rows = self.db.execute("SELECT fire_at FROM reminders WHERE task_id = ? AND status = 'pending' ORDER BY fire_at",
                               (task_id,))
        return [parse_iso(r[0]) for r in rows]

    def due_reminders(self, now: datetime) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM reminders WHERE status = 'pending' AND fire_at <= ? ORDER BY fire_at",
                               (iso(now),)).fetchall()

    def reminder(self, reminder_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()

    def mark_reminder(self, reminder_id: int, status: str, message_id: int | None = None) -> None:
        self.db.execute("UPDATE reminders SET status = ?, sent_at = ?, message_id = ? WHERE id = ?",
                        (status, self._now(), message_id, reminder_id))

    def snooze(self, task_id: int, minutes: int) -> datetime:
        fire = self.clock.now() + timedelta(minutes=minutes)
        self.db.execute("INSERT INTO reminders (task_id, fire_at, snooze) VALUES (?, ?, 1)", (task_id, iso(fire)))
        return fire

    def reminder_fired(self, task_id: int) -> None:
        """После пинга разовое напоминание закрывается, повторяющееся переезжает на следующую дату."""
        task = self.task(task_id)
        if task is None or task.kind != "reminder" or task.status != "open":
            return
        if self.db.execute("SELECT 1 FROM reminders WHERE task_id = ? AND status = 'pending'", (task_id,)).fetchone():
            return
        now = self._now()
        with self.tx():
            if task.repeat:
                today = self.clock.today()
                base = task.due or today
                following = recurrence.next_date(task.repeat, after=max(today, base), anchor=base)
                self.db.execute("UPDATE tasks SET due_date = ?, updated_at = ? WHERE id = ?",
                                (following.isoformat(), now, task_id))
                self._sync(self.task(task_id))
            else:
                self.db.execute("UPDATE tasks SET status = 'done', closed_at = ?, updated_at = ? WHERE id = ?",
                                (now, now, task_id))

    # --- счётчики ------------------------------------------------------------

    def counters(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM counters WHERE archived = 0 ORDER BY id").fetchall()

    def counter(self, counter_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM counters WHERE id = ?", (counter_id,)).fetchone()

    def add_counter(self, title: str, kind: str, *, emoji: str = "", day: str | None = None,
                    keyword: str = "") -> int:
        return self.db.execute(
            "INSERT INTO counters (title, emoji, kind, day, keyword, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (title.strip(), emoji.strip(), kind, day, keyword.strip().lower(), self._now())).lastrowid

    def update_counter(self, counter_id: int, **fields) -> sqlite3.Row | None:
        unknown = set(fields) - {"title", "emoji", "day", "keyword"}
        if unknown:
            raise ValueError(f"нельзя менять {', '.join(sorted(unknown))}")
        if fields:
            assignments = ", ".join(f"{key} = ?" for key in fields)
            self.db.execute(f"UPDATE counters SET {assignments} WHERE id = ?", (*fields.values(), counter_id))
        return self.counter(counter_id)

    def archive_counter(self, counter_id: int) -> None:
        self.db.execute("UPDATE counters SET archived = 1 WHERE id = ?", (counter_id,))

    def tasks_matching(self, keyword: str) -> list[Task]:
        """Открытые задачи, в названии которых есть слово (без учёта регистра и «ё»)."""
        wanted = _norm(keyword)
        return [t for t in self.open_tasks() + self.open_tasks("reminder") if wanted and wanted in _norm(t.title)]

    # --- дневник --------------------------------------------------------------

    def journal_day(self) -> date:
        """День записи: ночью, до 05:00, ещё прошедший день."""
        local = self.clock.local_now()
        return local.date() - timedelta(days=1) if local.hour < DAY_ROLLOVER_HOUR else local.date()

    def add_journal(self, text: str) -> int:
        return self.db.execute("INSERT INTO journal (day, at, text) VALUES (?, ?, ?)",
                               (self.journal_day().isoformat(), self._now(), text.strip())).lastrowid

    def journal_recent(self, limit: int = 6) -> list[sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM journal ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(reversed(rows))

    def journal_search(self, query: str, limit: int = 20) -> list[sqlite3.Row]:
        """Записи, где встречается хоть одно слово запроса (по первым четырём буквам), свежие первыми."""
        stems = _stems(query)
        if not stems:
            return []
        rows = self.db.execute("SELECT * FROM journal ORDER BY id DESC").fetchall()
        hits = [row for row in rows if stems & _stems(row["text"])]
        return hits[:limit]

    def journal_between(self, start: date, end: date) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM journal WHERE day BETWEEN ? AND ? ORDER BY id",
                               (start.isoformat(), end.isoformat())).fetchall()

    # --- фокус недели ---------------------------------------------------------

    def active_focus(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM focus WHERE status = 'active' ORDER BY id DESC LIMIT 1").fetchone()

    def focus(self, focus_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM focus WHERE id = ?", (focus_id,)).fetchone()

    def set_focus(self, title: str, week: date) -> int:
        """Новый фокус. Прежний активный закрывается как недоделанный, его шаги остаются задачами."""
        with self.tx():
            self.db.execute("UPDATE focus SET status = 'dropped', closed_at = ? WHERE status = 'active'",
                            (self._now(),))
            return self.db.execute("INSERT INTO focus (title, week, created_at) VALUES (?, ?, ?)",
                                   (title.strip(), week.isoformat(), self._now())).lastrowid

    def keep_focus(self, focus_id: int, week: date) -> None:
        self.db.execute("UPDATE focus SET week = ? WHERE id = ?", (week.isoformat(), focus_id))

    def close_focus(self, focus_id: int, status: str) -> None:
        if status not in ("done", "dropped"):
            raise ValueError(status)
        self.db.execute("UPDATE focus SET status = ?, closed_at = ? WHERE id = ?", (status, self._now(), focus_id))

    def focus_steps(self, focus_id: int) -> list[Task]:
        """Шаги фокуса по порядку, кроме убранных."""
        return self._tasks("t.focus_id = ? AND t.status != 'dropped'", (focus_id,), order=" ORDER BY t.id")

    def next_focus_step(self, focus_id: int) -> Task | None:
        return next((t for t in self.focus_steps(focus_id) if t.status == "open"), None)

    # --- дни, память, переписка, подтверждения ------------------------------

    def day_row(self, day: date) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM days WHERE day = ?", (day.isoformat(),)).fetchone()

    def mark_day(self, day: date, column: str) -> None:
        if column not in ("plan_sent_at", "review_sent_at", "week_sent_at", "diary_sent_at"):
            raise ValueError(column)
        with self.tx():
            self.db.execute("INSERT OR IGNORE INTO days (day) VALUES (?)", (day.isoformat(),))
            self.db.execute(f"UPDATE days SET {column} = ? WHERE day = ?", (self._now(), day.isoformat()))

    def memories(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM memory ORDER BY id").fetchall()

    def remember(self, text: str) -> int:
        return self.db.execute("INSERT INTO memory (text, created_at) VALUES (?, ?)", (text.strip(), self._now())).lastrowid

    def forget(self, memory_id: int) -> str | None:
        row = self.db.execute("SELECT text FROM memory WHERE id = ?", (memory_id,)).fetchone()
        if row:
            self.db.execute("DELETE FROM memory WHERE id = ?", (memory_id,))
        return row[0] if row else None

    def add_chat(self, role: str, content: str) -> None:
        self.db.execute("INSERT INTO chat (role, content, at) VALUES (?, ?, ?)", (role, content, self._now()))

    def recent_chat(self, limit: int = 12) -> list[sqlite3.Row]:
        rows = self.db.execute("SELECT role, content FROM chat ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return list(reversed(rows))

    def trim_chat(self, keep: int = 300) -> None:
        self.db.execute("DELETE FROM chat WHERE id NOT IN (SELECT id FROM chat ORDER BY id DESC LIMIT ?)", (keep,))

    def add_pending(self, payload: dict) -> int:
        return self.db.execute("INSERT INTO pending (payload, created_at) VALUES (?, ?)",
                               (json.dumps(payload, ensure_ascii=False), self._now())).lastrowid

    def take_pending(self, pending_id: int) -> dict | None:
        """Одноразово: второе нажатие той же кнопки ничего не сделает."""
        row = self.db.execute("SELECT * FROM pending WHERE id = ?", (pending_id,)).fetchone()
        if row is None or row["used"]:
            return None
        self.db.execute("UPDATE pending SET used = 1 WHERE id = ?", (pending_id,))
        if self.clock.now() - parse_iso(row["created_at"]) > timedelta(days=2):
            return None
        return json.loads(row["payload"])

    def done_events(self, start: date, end: date) -> list[sqlite3.Row]:
        """Сделанное за период с проектами — для итогов недели."""
        return self.db.execute(
            "SELECT e.day, e.title, p.name AS project FROM events e LEFT JOIN tasks t ON t.id = e.task_id "
            "LEFT JOIN projects p ON p.id = t.project_id WHERE e.kind = 'done' AND e.day BETWEEN ? AND ? "
            "ORDER BY e.id", (start.isoformat(), end.isoformat())).fetchall()

    def count_events(self, kind: str, start: date, end: date) -> int:
        return self.db.execute("SELECT COUNT(*) FROM events WHERE kind = ? AND day BETWEEN ? AND ?",
                               (kind, start.isoformat(), end.isoformat())).fetchone()[0]

    # --- привычки ------------------------------------------------------------

    def add_habit(self, title: str, schedule: str = "daily", remind_time: str | None = None) -> int:
        return self.db.execute("INSERT INTO habits (title, schedule, remind_time, created_at) VALUES (?, ?, ?, ?)",
                               (title.strip(), recurrence.habit_schedule(schedule), remind_time,
                                self._now())).lastrowid

    def habit(self, habit_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM habits WHERE id = ?", (habit_id,)).fetchone()

    def habits(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM habits WHERE archived = 0 ORDER BY id").fetchall()

    def update_habit(self, habit_id: int, **fields) -> sqlite3.Row | None:
        unknown = set(fields) - {"title", "schedule", "remind_time"}
        if unknown:
            raise ValueError(f"нельзя менять {', '.join(sorted(unknown))}")
        if "schedule" in fields:
            fields["schedule"] = recurrence.habit_schedule(fields["schedule"])
        if "title" in fields:
            fields["title"] = fields["title"].strip()
        if fields:
            assignments = ", ".join(f"{key} = ?" for key in fields)
            self.db.execute(f"UPDATE habits SET {assignments} WHERE id = ?", (*fields.values(), habit_id))
        return self.habit(habit_id)

    def archive_habit(self, habit_id: int) -> None:
        self.db.execute("UPDATE habits SET archived = 1 WHERE id = ?", (habit_id,))

    def mark_habit(self, habit_id: int, day: date, status: str | None) -> None:
        """status: done, skip (не в счёт, но и серию не рвёт) или None — снять отметку."""
        if status is None:
            self.db.execute("DELETE FROM habit_log WHERE habit_id = ? AND day = ?", (habit_id, day.isoformat()))
        else:
            self.db.execute("INSERT INTO habit_log (habit_id, day, status) VALUES (?, ?, ?) "
                            "ON CONFLICT(habit_id, day) DO UPDATE SET status = excluded.status",
                            (habit_id, day.isoformat(), status))

    def habit_log(self, habit_id: int, start: date, end: date) -> dict[str, str]:
        rows = self.db.execute("SELECT day, status FROM habit_log WHERE habit_id = ? AND day BETWEEN ? AND ?",
                               (habit_id, start.isoformat(), end.isoformat()))
        return {row["day"]: row["status"] for row in rows}

    def habit_ping_once(self, habit_id: int, day: date) -> bool:
        """True, если сегодня по этой привычке ещё не напоминали (и отмечает, что напомнили)."""
        cursor = self.db.execute("INSERT OR IGNORE INTO habit_pings (habit_id, day) VALUES (?, ?)",
                                 (habit_id, day.isoformat()))
        return cursor.rowcount == 1

    # --- цели ----------------------------------------------------------------

    def add_goal(self, title: str, *, why: str = "", unit: str = "", start: float = 0, target: float | None = None,
                 current: float | None = None, due_date: str | None = None, project_id: int | None = None) -> int:
        value = start if current is None else current
        now = self._now()
        with self.tx():
            goal_id = self.db.execute(
                "INSERT INTO goals (title, why, unit, start_value, target_value, current_value, due_date, project_id, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (title.strip(), why, unit, start, target, value, due_date, project_id, now)).lastrowid
            self.db.execute("INSERT INTO goal_log (goal_id, day, at, value, note) VALUES (?, ?, ?, ?, 'старт')",
                            (goal_id, self.clock.today().isoformat(), now, value))
        return goal_id

    def goal(self, goal_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()

    def goals(self, status: str = "active") -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM goals WHERE status = ? ORDER BY id", (status,)).fetchall()

    def update_goal(self, goal_id: int, **fields) -> sqlite3.Row | None:
        unknown = set(fields) - {"title", "why", "unit", "start_value", "target_value", "due_date", "project_id"}
        if unknown:
            raise ValueError(f"нельзя менять {', '.join(sorted(unknown))}")
        if fields:
            assignments = ", ".join(f"{key} = ?" for key in fields)
            self.db.execute(f"UPDATE goals SET {assignments} WHERE id = ?", (*fields.values(), goal_id))
        return self.goal(goal_id)

    def set_goal_value(self, goal_id: int, value: float, note: str = "") -> None:
        with self.tx():
            self.db.execute("UPDATE goals SET current_value = ? WHERE id = ?", (value, goal_id))
            self.db.execute("INSERT INTO goal_log (goal_id, day, at, value, note) VALUES (?, ?, ?, ?, ?)",
                            (goal_id, self.clock.today().isoformat(), self._now(), value, note))

    def close_goal(self, goal_id: int, status: str) -> None:
        if status not in ("done", "dropped", "active"):
            raise ValueError(status)
        self.db.execute("UPDATE goals SET status = ?, closed_at = ? WHERE id = ?",
                        (status, None if status == "active" else self._now(), goal_id))

    def goal_value_on(self, goal_id: int, day: date) -> float | None:
        """Значение на конец дня; если цель моложе — значение, с которым её завели."""
        row = self.db.execute("SELECT value FROM goal_log WHERE goal_id = ? AND day <= ? ORDER BY id DESC LIMIT 1",
                              (goal_id, day.isoformat())).fetchone()
        if row is None:
            row = self.db.execute("SELECT value FROM goal_log WHERE goal_id = ? ORDER BY id LIMIT 1",
                                  (goal_id,)).fetchone()
        return row[0] if row else None

    def goal_tasks(self, goal_id: int) -> tuple[int, int]:
        """(сделано, всего) по задачам цели, убранные не считаются."""
        row = self.db.execute("SELECT SUM(status = 'done'), SUM(status != 'dropped') FROM tasks WHERE goal_id = ?",
                              (goal_id,)).fetchone()
        return int(row[0] or 0), int(row[1] or 0)

    def goal_tasks_done(self, goal_id: int, start: date, end: date) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM events e JOIN tasks t ON t.id = e.task_id WHERE t.goal_id = ? AND e.kind = 'done' "
            "AND e.day BETWEEN ? AND ?", (goal_id, start.isoformat(), end.isoformat())).fetchone()[0]

    # --- служебное ---------------------------------------------------------

    def backup(self, destination: Path) -> None:
        target = sqlite3.connect(str(destination))
        try:
            self.db.backup(target)
        finally:
            target.close()

    def seed(self, projects: list[tuple[str, str]], memories: list[str], tasks: list[dict]) -> None:
        with self.tx():
            self.ensure_projects(projects)
            for text in memories:
                self.remember(text)
            for spec in tasks:
                project = self.find_project(spec.get("project", ""))
                self.add_task(spec["title"], project_id=project["id"] if project else None,
                              due_date=spec.get("date"), due_time=spec.get("time"),
                              remind_offsets=spec.get("remind"), is_main=spec.get("main", False),
                              notes=spec.get("notes", ""))
            self.set_setting("seeded", self._now())
