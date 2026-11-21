"""Упрощённый бот (16.11.2026): утро короткое, вечером и по воскресеньям тишина, привычки и цели спрятаны."""
from datetime import date

from bot import views
from bot.agent import TOOLS, Agent
from bot.app import COMMANDS, MENU
from tests.fakes import FakeLLM, message, press, tools
from tests.test_bot import Base

MONDAY = date(2026, 10, 5)


class SimpleTest(Base):
    async def test_morning_message_is_short(self):
        self.store.add_task("Сходить к стоматологу", due_date="2026-10-05", due_time="19:00")
        self.store.add_task("Лендинг: запустить страницу", due_date="2026-10-05", is_main=True)
        self.store.add_task("Первый снег", due_date="2026-10-03")
        for server in ("VDSina", "Cherry", "HostVDS"):
            self.store.add_task(f"Оплатить {server}", due_date="2026-10-06")
        self.store.add_task("Без даты")
        self.store.add_habit("Без сахара", "daily", "16:30")
        self.store.add_goal("Декабрь: рост дохода")
        self.clock.set("2026-10-05 11:00")
        await self.app.send_plan(MONDAY)
        body = self.tg.texts()[-1]
        labels = [b["text"] for row in self.tg.sent()[-1]["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(labels, ["☐ 1", "☐ 2", "☐ 3"])
        self.assertIn("1. ☐ 19:00 · Сходить к стоматологу\n2. ☐ Лендинг: запустить страницу\n"
                      "3. ⏳ Первый снег · <i>с 3 октября</i>", body)
        self.assertIn("<b>Завтра</b> · вторник, 6 октября\n• Оплатить VDSina\n• Оплатить Cherry\n• Оплатить HostVDS",
                      body)
        for hidden in ("Привычки", "сахар", "Цели", "Декабрь", "Без даты", "Скоро"):
            self.assertNotIn(hidden, body)
        self.assertLess(len(body.splitlines()), 20)

    async def test_overdue_capped_and_empty_day(self):
        for i in range(8):
            self.store.add_task(f"Хвост {i}", due_date="2026-10-01")
        await self.app.send_plan(MONDAY)
        body = self.tg.texts()[-1]
        self.assertEqual(len(self.buttons(self.tg.sent()[-1])), 5)
        self.assertIn("…и ещё 3 хвоста — в «Все задачи»", body)
        self.store.db.execute("UPDATE tasks SET status = 'done'")
        await self.app.send_plan(MONDAY)
        empty = self.tg.texts()[-1]
        self.assertIn("На сегодня пусто. Напиши, что сделать, — запишу.", empty)
        self.assertNotIn("💬", empty)  # без второй строки о том же
        self.assertIsNone(self.tg.sent()[-1].get("reply_markup"))

    async def test_only_morning_message_is_scheduled(self):
        self.store.add_habit("Поесть два раза", "daily", "16:30")
        self.store.add_task("Пост", due_date="2026-10-04")
        self.store.mark_day(date(2026, 10, 4), "plan_sent_at")
        for moment in ("2026-10-04 16:30", "2026-10-04 20:00", "2026-10-04 21:30", "2026-10-04 23:59"):
            self.clock.set(moment)  # 4 октября — воскресенье: раньше тут были разбор и итоги недели
            await self.app.tick()
            await self.settle()
        self.assertEqual(self.tg.sent(), [])

    async def test_today_list_has_no_habits(self):
        self.store.add_habit("Прогулка", "daily")
        task = self.store.add_task("Пост", due_date="2026-10-04")
        await self.app.handle_update(message("📋 Сегодня"))
        sent = self.tg.sent()[-1]
        self.assertEqual(self.buttons(sent), [f"t:{task.id}:2026-10-04"])
        await self.app.handle_update(press(f"t:{task.id}:2026-10-04"))
        self.assertEqual(self.store.task(task.id).status, "done")
        await self.app.handle_update(press(f"t:{task.id}:today:2026-10-04"))  # кнопка старого формата
        self.assertEqual(self.store.task(task.id).status, "open")

    async def test_old_buttons_and_commands(self):
        for data in ("hb:1:today:2026-10-04", "hp:1:2026-10-04:done", "gl:1:inc", "rv:end:2026-10-04",
                     "tr:start", "dm:start", "p:goals"):
            await self.app.handle_update(press(data))
        answers = [p.get("text") for m, p in self.tg.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers, ["Кнопка устарела"] * 7)
        await self.app.handle_update(message("/habits"))
        self.assertIn("Не знаю такой команды", self.tg.texts()[-1])
        self.assertEqual(MENU["keyboard"], [[{"text": "📋 Сегодня"}, {"text": "🧭 Что сейчас?"},
                                             {"text": "📂 Все задачи"}]])
        self.assertEqual([c for c, _ in COMMANDS], ["today", "now", "tasks", "sos", "memory", "settings", "help"])

    async def test_notice_once_for_existing_users(self):
        self.store.set_setting("welcomed", "2026-10-04T08:44:42Z")
        await self.app.startup()
        await self.app.startup()
        notices = [p for p in self.tg.sent() if "Сделал меня проще" in p["text"]]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["reply_markup"], MENU)

    async def test_sos_still_works_without_llm(self):
        await self.app.handle_update(message("/sos"))
        self.assertIn("sos:dark", self.buttons(self.tg.sent()[-1]))
        await self.app.handle_update(press("sos:dark"))
        self.assertIn("8 800 333 44 34", self.tg.edits()[-1]["text"])
        await self.app.handle_update(press("sos:anchor"))
        self.assertIn("Ось", self.tg.edits()[-1]["text"])

    async def test_agent_knows_nothing_about_habits_and_goals(self):
        self.store.add_habit("Без сахара", "daily")
        self.store.add_goal("Собрать на отпуск", target=45)
        prompt = Agent(self.store, FakeLLM()).system_prompt("json")
        self.assertNotIn("Без сахара", prompt)
        self.assertNotIn("Собрать на отпуск", prompt)
        self.assertIn("Привычек и целей в боте больше нет", prompt)
        names = {t["name"] for t in TOOLS}
        self.assertFalse(names & {"add_habit", "check_habit", "add_goal", "log_progress"})
        self.assertNotIn("goal_id", str(TOOLS))

    async def test_set_schedule_only_morning(self):
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([tools(("set_schedule", {"plan_time": "10:30"}))]))
        await self.app.handle_update(message("присылай дела в 10:30"))
        self.assertEqual(self.store.setting("plan_time"), "10:30")
        self.assertIn("пришлю в 10:30", self.tg.texts()[-1])

    async def test_daily_reminder_created_after_its_time_starts_tomorrow(self):
        self.clock.set("2026-10-29 11:38")
        task = self.store.add_task("Провести оплаты", kind="reminder", repeat="daily", due_time="01:00")
        self.assertEqual(self.store.task(task.id).due_date, "2026-10-30")
        self.assertEqual([self.clock.local(x).strftime("%d.%m %H:%M") for x in self.store.pending_reminders(task.id)],
                         ["30.10 01:00"])
        self.clock.set("2026-10-30 01:00")
        await self.app.tick()
        self.assertIn("Провести оплаты", self.tg.texts()[-1])
        self.assertEqual(self.store.task(task.id).due_date, "2026-10-31")

    async def test_stuck_reminder_healed_on_startup(self):
        self.clock.set("2026-10-29 11:38")
        task = self.store.add_task("Провести оплаты", kind="reminder", repeat="daily", due_time="01:00")
        # как в базе на сервере: дата в прошлом и ни одного срабатывания впереди
        self.store.db.execute("UPDATE tasks SET due_date = '2026-10-29' WHERE id = ?", (task.id,))
        self.store.db.execute("DELETE FROM reminders WHERE task_id = ?", (task.id,))
        self.clock.set("2026-11-16 20:30")
        self.store.set_setting("welcomed", "x")
        await self.app.startup()
        self.assertEqual(self.store.task(task.id).due_date, "2026-11-17")
        self.assertEqual(len(self.store.pending_reminders(task.id)), 1)
        self.assertEqual(self.store.heal_reminders(), [])

    async def test_help_mentions_only_what_exists(self):
        await self.app.handle_update(message("/help"))
        body = self.tg.texts()[-1]
        for gone in ("привычк", "Цели", "разбор", "итоги недели", "/triage", "/weekly"):
            self.assertNotIn(gone, body)
        self.assertIn(views.h("📋 Сегодня"), body)
