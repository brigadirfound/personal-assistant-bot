"""Тексты и клавиатуры сообщений. Всё, что пришло от человека или модели, экранируется."""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta

from . import recurrence, ru
from .daily import MAX_OVERDUE, DayData
from .sos import ANCHOR, SOS
from .store import Task


def h(text) -> str:
    return html.escape(str(text), quote=False)


def btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def short(text: str, limit: int = 40) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def md_to_html(text: str) -> str:
    """Лёгкая разметка модели (**жирный**, *курсив*, списки, ```блоки```) → HTML для Telegram.

    Блок ``` становится <pre>: в Telegram его копируют одним нажатием. Внутри блока ничего не размечается.
    """
    blocks: list[str] = []

    def keep(match) -> str:
        blocks.append(match.group(1).strip("\n"))
        return f"\x00{len(blocks) - 1}\x00"

    s = re.sub(r"```[^\n`]*\n?(.*?)```", keep, h(text.strip()), flags=re.S)
    s = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", s, flags=re.M)
    s = re.sub(r"^\s*[-*•]\s+", "• ", s, flags=re.M)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"__(.+?)__", r"<b>\1</b>", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", s)
    s = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)
    # После строки, целиком набранной жирным, — пустая строка: заголовок не слипается с текстом.
    s = re.sub(r"^(<b>[^<\n]+</b>[:.!]?)\n(?=\S)", r"\1\n\n", s, flags=re.M)
    return re.sub(r"\x00(\d+)\x00", lambda m: f"<pre>{blocks[int(m.group(1))]}</pre>", s)


def strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Telegram берёт до 4096 символов: режем по строкам."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _flags(task: Task) -> str:
    marks = (["★"] if task.is_main else []) + (["🔁"] if task.repeat else [])
    return " " + " ".join(marks) if marks else ""


def _day_label(day: date, today: date) -> str:
    """сегодня, завтра, ср, 18 ноября."""
    delta = (day - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    return f"{ru.WEEKDAYS_SHORT[day.weekday()]}, {ru.day_month(day, today)}"


def _remind_label(moment: datetime, due: date | None, today: date, mixed: bool) -> str:
    """в 13:00 — в день задачи; если есть и заранее — «в сам день в 10:00»; иначе с днём: 17 ноября в 10:00."""
    if due is not None and moment.date() == due:
        return f"в сам день в {moment:%H:%M}" if mixed else f"в {moment:%H:%M}"
    return f"{_day_label(moment.date(), today)} в {moment:%H:%M}"


def receipt(task: Task, reminders: list[datetime], today: date) -> str:
    """Что записано, блоком: название жирным, срок и проект, когда напомню, заметка."""
    lines = [f"<b>{h(task.title)}</b>"]
    when = "📅 " + (_day_label(task.due, today) if task.due else "без даты")
    if task.due_time:
        when += f", {task.due_time}"
    details = [when]
    if task.repeat:
        details.append("🔁 " + recurrence.describe(task.repeat))
    if task.project:
        details.append(f"{task.emoji} {h(task.project)}".strip())
    if task.is_main:
        details.append("★ главное")
    lines.append(" · ".join(details))
    if reminders:
        mixed = any(r.date() != task.due for r in reminders[:3])
        labels = [_remind_label(r, task.due, today, mixed) for r in reminders[:3]]
        lines.append("⏰ напомню " + (", ".join(labels[:-1]) + " и " + labels[-1] if len(labels) > 1 else labels[0]))
    if task.notes.strip():
        lines.append(f"<i>📝 {h(short(' '.join(task.notes.split()), 160))}</i>")
    return "\n".join(lines)


# --- карточка «Сегодня» и списки --------------------------------------------------

DIARY_MORNING = "📝 <b>Дневник:</b> как ты сегодня? Ответь парой слов или голосовым."
DIARY_NIGHT = "🌙 Как прошёл день? Пара слов или голосовое — запишу в дневник."
FOCUS_NEW = "Что главное на этой неделе? Напиши одним сообщением — разобью на шаги."
BUTTONS_IN_ROW = 5


def bar(done: int, total: int, width: int = 10) -> str:
    filled = round(width * done / total) if total else 0
    return "▓" * filled + "░" * (width - filled)


def _card_order(task: Task, today: date):
    """Порядок дел в карточке не меняется, когда дело отмечено: номера кнопок остаются на месте."""
    return (task.due_time is None, task.due_time or "", not task.is_main, bool(task.due and task.due < today),
            task.id)


def card(data: DayData, line_html: str, morning: bool = False) -> tuple[str, dict | None]:
    """Карточка дня: дела списком с номерами и кнопки-номера под ними, дальше фокус, счётчики, завтра."""
    today, stamp = data.today, data.today.isoformat()
    done_ids = {t.id for t in data.done}
    step_id = data.focus_step.id if data.focus_step else None
    tasks = sorted(data.open_items + data.done, key=lambda t: _card_order(t, today))
    lines = [f"<b>{h(ru.cap(ru.long_date(today)))}</b>", ""]

    if tasks:
        lines.append(f"<b>📋 Дела</b> · {len(done_ids)} из {len(tasks)}  {bar(len(done_ids), len(tasks))}")
    else:
        lines += ["<b>📋 Дела</b>", "На сегодня пусто. Напиши, что сделать, — запишу."]
    buttons = []
    for number, t in enumerate(tasks, 1):
        title = h(t.title)
        if t.due_time and t.due_date == stamp:
            title = f"{t.due_time} · {title}"
        if t.id in done_ids:
            lines.append(f"{number}. ✅ <s>{title}</s>")
        elif t.id == step_id:
            lines.append(f"{number}. 🎯 {title}")
        elif t.due and t.due < today:
            lines.append(f"{number}. ⏳ {title} · <i>с {ru.day_month(t.due, today)}</i>")
        else:
            lines.append(f"{number}. ☐ {title}")
        buttons.append(btn(f"{'✅' if t.id in done_ids else '☐'} {number}", f"t:{t.id}:{stamp}"))
    if len(data.overdue) > MAX_OVERDUE:
        more = len(data.overdue) - MAX_OVERDUE
        lines.append(f"<i>…и ещё {more} {ru.plural(more, 'хвост', 'хвоста', 'хвостов')} — в «Все задачи»</i>")

    if data.focus_question == "new":
        lines += ["", "<b>🎯 Фокус недели</b>", FOCUS_NEW]
    elif data.focus_title:
        lines += ["", f"<b>🎯 Фокус недели: {h(data.focus_title)}</b>"]
        if data.focus_question == "continue":
            lines.append("Новая неделя — продолжаем или берём новый? Напиши.")
        elif data.focus_step:
            number = next(i for i, t in enumerate(tasks, 1) if t.id == step_id)
            lines.append(f"Шаг на сегодня — №{number} в списке.")
        elif data.focus_finished:
            lines.append("Все шаги сделаны 🔥 Напиши, закрыть фокус или добавить шаги.")
        else:
            lines.append("Шаг на сегодня сделан ✅ Следующий — завтра.")

    if data.counters:
        lines.append("")
        for c in data.counters:
            lines.append(f"{c.emoji} <b>{h(c.title)}:</b> {h(c.value)}".strip())
            if c.detail:
                lines.append(f"<i>{h(c.detail)}</i>")

    if data.tomorrow:
        tomorrow = today + timedelta(days=1)
        lines += ["", f"<b>Завтра</b> · {h(ru.long_date(tomorrow))}"]
        lines += [f"• {h(t.due_time + ' · ') if t.due_time else ''}{h(t.title)}" for t in data.tomorrow[:3]]
        if len(data.tomorrow) > 3:
            lines.append(f"<i>и ещё {len(data.tomorrow) - 3}</i>")
    if line_html:
        lines += ["", f"💬 <i>{line_html}</i>"]
    if morning and not data.journal_today and not data.focus_question:
        lines += ["", DIARY_MORNING]

    rows = [buttons[i:i + BUTTONS_IN_ROW] for i in range(0, len(buttons), BUTTONS_IN_ROW)]
    return "\n".join(lines), ({"inline_keyboard": rows} if rows else None)


def upcoming_message(today: date, overdue: list[Task], by_day: list[tuple[date, list[Task]]], undated: int,
                     later: int) -> tuple[str, dict]:
    """«Все задачи» коротко: хвосты, ближайшие две недели по дням, остальное — числом."""
    lines = ["<b>📂 Все задачи</b>"]
    if overdue:
        lines += ["", "<b>⏳ Хвосты</b>"]
        lines += [f"• {h(t.title)} · <i>с {ru.day_month(t.due, today)}</i>" for t in overdue]
    for day, tasks in by_day:
        if not tasks:
            continue
        delta = (day - today).days
        head = {0: "Сегодня", 1: "Завтра"}.get(delta, ru.cap(ru.WEEKDAYS[day.weekday()]))
        lines += ["", f"<b>{head}</b> · {ru.day_month(day, today)}"]
        lines += [f"• {h(t.due_time + ' · ') if t.due_time else ''}{h(t.title)}{_flags(t)}" for t in tasks]
    if len(lines) == 1:
        lines += ["", "На две недели вперёд пусто."]
    rest = [x for x in (f"без даты — {undated}" if undated else "", f"позже — {later}" if later else "") if x]
    if rest:
        lines += ["", "<i>Ещё: " + ", ".join(rest) + "</i>"]
    return "\n".join(lines), {"inline_keyboard": [[btn("📜 Показать всё", "p:full")]]}


def all_message(groups: list[tuple[str, list[Task]]], reminders: list[Task], today: date) -> str:
    lines = ["<b>Все задачи</b>"]
    for header, tasks in groups:
        lines += ["", f"<b>{header}</b> · {len(tasks)}"]
        lines += [f"• {h(t.title)}{_flags(t)} <i>— {ru.due_text(t.due_date, t.due_time, today)}</i>" for t in tasks]
    if reminders:
        lines += ["", f"<b>🔔 Напоминания</b> · {len(reminders)}"]
        for t in reminders:
            repeat = f", {recurrence.describe(t.repeat)}" if t.repeat else ""
            lines.append(f"• {h(t.title)} <i>— {ru.due_text(t.due_date, t.due_time, today)}{repeat}</i>")
    if len(lines) == 1:
        lines += ["", "Задач нет. Напиши, что сделать, — запишу."]
    return "\n".join(lines)


# --- откаты -----------------------------------------------------------------------

def sos_menu() -> tuple[str, dict]:
    rows = [[btn(label, f"sos:{key}")] for key, label, _ in SOS]
    rows.append([btn("🪨 На чём держаться", "sos:anchor")])
    return ("🆘 <b>Что случилось?</b>\nОткаты будут, это нормально. Важно не дать им развернуть тебя назад.",
            {"inline_keyboard": rows})


def sos_card(key: str) -> tuple[str, dict]:
    back = {"inline_keyboard": [[btn("← Назад", "sos:menu")]]}
    if key == "menu":
        return sos_menu()
    if key == "anchor":
        return ANCHOR, back
    for k, label, text in SOS:
        if k == key:
            return f"<b>{h(label)}</b>\n\n{h(text)}", back
    return sos_menu()


# --- напоминания и быстрые записи -------------------------------------------------

def reminder_message(task: Task, reminder_id: int, fire_local: datetime, due_local: datetime | None,
                     today: date, late_minutes: int) -> tuple[str, dict]:
    heads_up = due_local is not None and fire_local < due_local - timedelta(minutes=1)
    lines = []
    if late_minutes >= 10:
        lines.append(f"<i>С опозданием на {ru.duration(late_minutes)}: бот был недоступен.</i>")
    if heads_up:
        left = int((due_local - fire_local).total_seconds() // 60)
        lines.append(f"⏰ Через {ru.duration(left)}: <b>{h(task.title)}</b>")
        lines.append(ru.cap(ru.due_text(task.due_date, task.due_time, today)))
    else:
        lines.append(f"{'🔔' if task.kind == 'reminder' else '⏰'} <b>{h(task.title)}</b>")
    if task.repeat:
        lines.append("🔁 " + recurrence.describe(task.repeat))
    if task.notes:
        lines.append(f"<i>{h(short(task.notes, 300))}</i>")
    rid = reminder_id
    if task.kind == "reminder":
        rows = [[btn("👌 Ок", f"rm:{rid}:ok"), btn("+15 мин", f"rm:{rid}:s15"), btn("+1 час", f"rm:{rid}:s60")]]
    elif heads_up:
        rows = [[btn("✅ Уже сделано", f"rm:{rid}:done"), btn("👌 Ок", f"rm:{rid}:ok")]]
    else:
        rows = [[btn("✅ Готово", f"rm:{rid}:done"), btn("+15 мин", f"rm:{rid}:s15"), btn("+1 час", f"rm:{rid}:s60")],
                [btn("➡️ На завтра", f"rm:{rid}:tm")]]
    return "\n".join(lines), {"inline_keyboard": rows}


def capture_keyboard(task_id: int) -> dict:
    return {"inline_keyboard": [
        [btn("Сегодня", f"cap:{task_id}:d0"), btn("Завтра", f"cap:{task_id}:d1"), btn("Без даты", f"cap:{task_id}:nd")],
        [btn("🗑 Не надо", f"cap:{task_id}:x")]]}


def confirm_keyboard(pending_id: int) -> dict:
    return {"inline_keyboard": [[btn("Да", f"cf:{pending_id}:y"), btn("Нет", f"cf:{pending_id}:n")]]}


def offer_keyboard(pending_id: int) -> dict:
    return {"inline_keyboard": [[btn("➕ Записать", f"cf:{pending_id}:y"), btn("✖ Не надо", f"cf:{pending_id}:n")]]}


NOW_HINT = (
    "[владелец нажал «🧭 Что сейчас?»: не знает, за что взяться. Посмотри на время, его распорядок из памяти (смена, сон, "
    "выходной), дела на сегодня, хвосты, шаг фокуса и последние записи дневника. Выбери ОДНО дело на ближайший час "
    "с учётом времени и его сил. Сейчас его смена — не отрывай от работы: предложи только то, что влезает в перерыв "
    "на 5–10 минут, или прямо скажи держать фокус на смене, а дело — после. Ночь или он только после смены — "
    "предложи отдохнуть, а дело — на утро. Ответ строго так: первая строка — **Сейчас: <дело>**; вторая — почему "
    "именно это, одной фразой; дальше два-три пункта «- …» — первые шаги по 5–10 минут; последняя — «👉 …» чем "
    "закончить. Дело уже есть в задачах — не заводи его заново.]"
)

ADVICE_NOTICE = (
    "🧭 <b>Новая кнопка «Что сейчас?»</b>\n"
    "Не знаешь, за что взяться, — жми: подскажу одно дело на ближайший час и первые шаги.\n\n"
    "Ещё: советы теперь коротко и по пунктам, а под советом с конкретными делами — кнопка «➕ Записать»."
)


# --- справка ----------------------------------------------------------------------

def help_text(plan_time: str, diary_time: str, llm_on: bool, voice_on: bool) -> str:
    lines = [
        "<b>Я твой личный ассистент.</b>",
        "",
        "Пиши мне как человеку" + (" или говори голосом" if voice_on else "") + ":",
        "• «завтра в 15 созвон с клиентом, напомни за час»",
        "• «каждый понедельник в 10 отклики на заказы»",
        "• «что у меня на неделе?», «перенеси пост на пятницу»",
        "• «не могу собраться» — помогу сдвинуться с места",
        "",
        "• «фокус недели — запустить лендинг» — разобью на шаги, буду давать по одному в день",
        "• «как прошёл день: …» — запишу в дневник, потом найду: «что я думал про лендинг?»",
        "",
        f"Утром в {plan_time} присылаю карточку дня: дела галочками, фокус, счётчики. Она обновляется сама, "
        f"когда отмечаешь дела. В {diary_time} спрошу, как прошёл день. Больше сам не пишу — только напоминания.",
        "",
        "Внизу две кнопки: 📋 Сегодня и 📂 Все задачи. Счётчики заводятся словами: «считай дни без сахара с 1 декабря».",
        "/sos — что делать, когда тяжело. /memory — что я о тебе помню. /settings — время утреннего сообщения.",
    ]
    if not llm_on:
        lines += ["", "<i>Нейросеть пока не подключена: понимаю простые даты («завтра в 15», «в пятницу», "
                      "«15-го») и кнопки.</i>"]
    if not voice_on:
        lines += ["", "<i>Голосовые заработают, когда в настройках появится ключ Groq.</i>"]
    return "\n".join(lines)


def welcome_text(total: int, plan_time: str) -> str:
    return (
        "Привет! Я на связи 🚀\n\n"
        f"Записал {total} {ru.plural(total, 'задачу', 'задачи', 'задач')} из стартового списка. "
        f"Каждое утро в {plan_time} пришлю дела на день, в остальное время — только напоминания.\n\n"
        "Пиши мне обычным текстом, например: «завтра в 15 созвон с клиентом, напомни за час»."
    )


SIMPLE_NOTICE = (
    "🧹 <b>Сделал меня проще</b>\n\n"
    "Привычки, цели, вечерний разбор и итоги недели убрал — больше не будут дёргать. Всё, что ты отмечал, "
    "сохранено, вернуть можно в любой момент.\n\n"
    "Что осталось:\n"
    "• утром — короткий список дел на день;\n"
    "• напоминания, которые ты ставишь;\n"
    "• разговор: текст, голосовые, скриншоты.\n\n"
    "Внизу две кнопки: 📋 Сегодня и 📂 Все задачи. /sos — на тяжёлый момент."
)


CARD_NOTICE = (
    "✨ <b>Что нового</b>\n\n"
    "📋 <b>Сегодня</b> — теперь карточка дня: галочки, «сделано 2 из 5», фокус недели и счётчики "
    "(например, дни до отпуска). Отмечаешь дело — карточка обновляется сама, новых сообщений нет.\n"
    "📂 <b>Все задачи</b> — хвосты и две недели вперёд по дням, остальное по кнопке.\n"
    "🎯 <b>Фокус недели</b> — по понедельникам спрошу, что главное, разобью на шаги и буду давать по одному в день.\n"
    "📓 <b>Дневник</b> — утром в карточке и ночью в 01:15 спрошу, как ты. Ответишь — запомню, потом найду: "
    "«что я решал про лендинг?».\n\n"
    "Свои счётчики заводятся словами: «считай дни без сахара с сегодня»."
)
