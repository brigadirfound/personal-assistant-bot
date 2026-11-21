"""Бот целиком: нейросеть с инструментами, кнопки, напоминания, план и разбор."""
import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path

from bot import seed
from bot.agent import Agent
from bot.app import App
from bot.llm import LLMError
from bot.store import Store
from bot.telegram import TelegramError
from tests.fakes import OWNER, FakeClock, FakeLLM, FakeTelegram, message, press, text, tools


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.clock = FakeClock("2026-10-04 14:00")
        self.store = Store(":memory:", self.clock)
        self.store.ensure_projects(seed.PROJECTS)
        self.tg = FakeTelegram()
        self.make_app(FakeLLM(enabled=False))

    async def asyncTearDown(self):
        self.store.close()
        self.folder.cleanup()

    def make_app(self, llm):
        self.llm = llm
        self.app = App(self.store, self.tg, llm, owner_id=OWNER, data_dir=Path(self.folder.name))
        return self.app

    async def settle(self):
        while self.app._background:
            await asyncio.gather(*list(self.app._background), return_exceptions=True)

    @staticmethod
    def buttons(sent: dict) -> list[str]:
        return [b["callback_data"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]


class AgentTest(Base):
    async def test_native_add_with_reminder(self):
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("add_task", {"title": "Сдать сайт стоматологии", "project": "сайты",
                                           "date": "2026-10-15", "remind_before": ["2d", "0"]}), say="Записал.")])
        out = await Agent(self.store, llm).respond("15-го сдать сайт стоматологии, напомни за два дня и в сам день")
        self.assertIsNone(out.failed)
        self.assertEqual(out.reply, "Записал.")
        self.assertEqual(len(llm.requests), 1)  # всё записалось — второй запрос к модели не нужен
        task = self.store.find_open_by_title("Сдать сайт стоматологии")
        self.assertEqual(task.project, "Клиенты и сайты")
        self.assertEqual([self.clock.local(x).strftime("%m-%d %H:%M") for x in self.store.pending_reminders(task.id)],
                         ["10-13 10:00", "10-15 10:00"])
        self.assertEqual(out.receipts[0], "➕ <b>Сдать сайт стоматологии</b>\n📅 чт, 15 октября · 💻 Клиенты и сайты\n"
                                          "⏰ напомню вт, 13 октября в 10:00 и в сам день в 10:00")
        self.assertEqual(llm.requests[0]["tools"][0]["name"], "add_task")
        self.assertIn(f"#{task.id}", self.store.recent_chat()[-1]["content"])

    async def test_lookup_needs_second_round(self):
        self.store.add_task("Пост", due_date="2026-10-05")
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("list_tasks", {"filter": "tomorrow"})), text("Завтра у тебя пост.")])
        out = await Agent(self.store, llm).respond("что у меня завтра?")
        self.assertEqual(out.reply, "Завтра у тебя пост.")
        result = llm.requests[1]["messages"][-1]
        self.assertEqual(result["role"], "tool")
        self.assertIn('"ok": true', result["content"])

    async def test_bad_date_goes_back_to_model(self):
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("add_task", {"title": "Звонок", "date": "2026-10-01"})),
                       tools(("add_task", {"title": "Звонок", "date": "2026-10-05"})),
                       text("Поставил на завтра.")])
        out = await Agent(self.store, llm).respond("позвонить")
        self.assertIn("уже прошла", llm.requests[1]["messages"][-1]["content"])
        self.assertEqual(self.store.find_open_by_title("Звонок").due_date, "2026-10-05")
        self.assertEqual(len(out.receipts), 1)

    async def test_duplicate_is_refused(self):
        self.store.add_task("Пост в «ИИ Вакансии»")
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("add_task", {"title": "пост в «ИИ вакансии»"})), text("Такая уже есть.")])
        out = await Agent(self.store, llm).respond("запиши пост в ии вакансии")
        self.assertIn("уже есть", llm.requests[1]["messages"][-1]["content"])
        self.assertEqual(len(self.store.open_tasks()), 1)
        self.assertEqual(out.receipts, [])

    async def test_same_title_on_different_dates_is_fine(self):
        self.store.set_setting("llm_mode", "native")
        payments = [("add_task", {"title": "Платёж по кредиту — 30 000 ₽", "date": day, "remind_before": ["7d", "0"]})
                    for day in ("2026-12-25", "2027-02-25", "2027-04-25")]
        llm = FakeLLM([tools(*payments, ("add_task", {"title": "Платёж по кредиту — 30 000 ₽",
                                                      "date": "2027-04-25"}))])
        out = await Agent(self.store, llm).respond("поставь платежи")
        self.assertEqual(len(self.store.open_tasks()), 3)
        self.assertEqual(len(out.receipts), 3)
        self.assertEqual(len(llm.requests), 2)  # дубль на ту же дату вернулся модели ошибкой

    async def test_json_mode_with_lookup(self):
        task = self.store.add_task("Пост в «ИИ Вакансии»", due_date="2026-10-05")
        llm = FakeLLM([text('{"actions": [{"tool": "list_tasks", "args": {"filter": "tomorrow"}}]}'),
                       text('```json\n{"actions": [{"tool": "complete_task", "args": {"id": %d}}], '
                            '"reply": "Закрыл, красава."}\n```' % task.id)])
        out = await Agent(self.store, llm).respond("пост в ии вакансии уже сделал")
        self.assertEqual(out.reply, "Закрыл, красава.")
        self.assertEqual(self.store.task(task.id).status, "done")
        self.assertIsNone(llm.requests[0]["tools"])
        self.assertIn("Инструменты вызываются через JSON", llm.requests[0]["system"])
        self.assertIn("Результаты действий", llm.requests[1]["messages"][-1]["content"])

    async def test_move_one_task_and_clear_date(self):
        task = self.store.add_task("Пост", due_date="2026-10-05", due_time="12:00")
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("move_tasks", {"ids": [task.id], "date": "2026-10-07"})),
                       tools(("move_tasks", {"ids": [task.id], "date": ""}))])
        agent = Agent(self.store, llm)
        await agent.respond("перенеси пост на среду")
        moved = self.store.task(task.id)
        self.assertEqual((moved.due_date, moved.due_time, moved.postponed), ("2026-10-07", "12:00", 1))
        await agent.respond("убери у поста дату")
        cleared = self.store.task(task.id)
        self.assertEqual((cleared.due_date, cleared.due_time), (None, None))
        self.assertEqual(self.store.pending_reminders(task.id), [])

    async def test_native_400_switches_to_json(self):
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([LLMError("400 Bad request"), text('{"actions": [], "reply": "Привет!"}')])
        out = await Agent(self.store, llm).respond("привет")
        self.assertEqual(out.reply, "Привет!")
        self.assertEqual(self.store.setting("llm_mode"), "json")

    async def test_failure_is_remembered(self):
        out = await Agent(self.store, FakeLLM([LLMError("сеть: TimeoutError")])).respond("напоминай день в день")
        self.assertTrue(out.failed)
        history = [row["content"] for row in self.store.recent_chat()]
        self.assertEqual(history[0], "напоминай день в день")
        self.assertIn("[Сбой: нейросеть не ответила", history[1])
        llm = FakeLLM([text("Прости, я подвис. Ставлю напоминания.")])
        await Agent(self.store, llm).respond("а че она не отвечает то")
        sent = [m["content"] for m in llm.requests[0]["messages"]]
        self.assertIn("напоминай день в день", sent)
        self.assertTrue(any("[Сбой" in m for m in sent))
        self.assertIn("Ты бот, а не человек на связи", llm.requests[0]["system"])

    async def test_context(self):
        self.store.add_task("Пост", due_date="2026-10-05", is_main=True)
        self.store.remember("Главное — клиенты на сайты")
        prompt = Agent(self.store, FakeLLM()).system_prompt("native")
        self.assertIn("Сейчас: воскресенье, 4 октября 2026, 14:00", prompt)
        self.assertIn("пн 2026-10-05", prompt)
        self.assertIn("2026-10-05 · без проекта · главное · Пост", prompt)
        self.assertIn("[1] Главное — клиенты на сайты", prompt)
        self.assertNotIn("Инструменты вызываются через JSON", prompt)


class ChatTest(Base):
    async def test_stranger_is_ignored(self):
        await self.app.handle_update(message("привет", user=999))
        await self.app.handle_update(press("p:today", user=999))
        self.assertEqual(self.tg.sent(), [])

    async def test_start_shows_menu(self):
        await self.app.handle_update(message("/start"))
        self.assertIn("keyboard", self.tg.sent()[0]["reply_markup"])
        self.assertIn("Нейросеть пока не подключена", self.tg.texts()[0])

    async def test_capture_without_llm(self):
        await self.app.handle_update(message("завтра в 15 созвон с клиентом"))
        task = self.store.find_open_by_title("Созвон с клиентом")
        self.assertEqual((task.due_date, task.due_time), ("2026-10-05", "15:00"))
        self.assertIn("завтра в 15:00", self.tg.texts()[-1])
        await self.app.handle_update(press(f"cap:{task.id}:nd"))
        self.assertIsNone(self.store.task(task.id).due_date)

    async def test_llm_down_offers_retry_instead_of_junk_task(self):
        self.make_app(FakeLLM([LLMError("сеть: TimeoutError"), LLMError("сеть: TimeoutError"),
                               text("Теперь ответил.")]))
        await self.app.handle_update(message("да какого специалиста ты о чём?"))
        self.assertEqual(self.store.open_tasks(), [])
        warning = self.tg.sent()[-1]
        self.assertIn("Нейросеть не ответила вовремя", warning["text"])
        again, _, _ = self.buttons(warning)
        await self.app.handle_update(press(again))
        retry_warning = self.tg.sent()[-1]
        self.assertIn("Нейросеть не ответила вовремя", retry_warning["text"])
        await self.app.handle_update(press(self.buttons(retry_warning)[0]))
        self.assertIn("Теперь ответил.", self.tg.texts()[-1])
        self.assertEqual(self.store.open_tasks(), [])

    async def test_failed_message_can_become_task(self):
        self.make_app(FakeLLM([LLMError("сеть: TimeoutError")]))
        await self.app.handle_update(message("завтра в 10 оплатить сервер"))
        await self.app.handle_update(press(self.buttons(self.tg.sent()[-1])[1]))
        self.assertEqual(self.store.find_open_by_title("Оплатить сервер").due_date, "2026-10-05")
        await self.app.handle_update(press(self.buttons(self.tg.sent()[-2])[1]))
        self.assertIn("неактуально", self.tg.edits()[-1]["text"])

    async def test_agent_reply_and_confirmation(self):
        task = self.store.add_task("Снять копию с lovable")
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([tools(("drop_tasks", {"ids": [task.id]}))]))
        await self.app.handle_update(message("убери задачу про lovable"))
        question = self.tg.sent()[-1]
        self.assertIn("Убрать 1 задачу?", question["text"])
        self.assertEqual(self.store.task(task.id).status, "open")
        yes = self.buttons(question)[0]
        await self.app.handle_update(press(yes))
        self.assertEqual(self.store.task(task.id).status, "dropped")
        await self.app.handle_update(press(yes))
        self.assertIn("неактуально", self.tg.edits()[-1]["text"])

    async def test_lists(self):
        self.store.add_task("Пост", due_date="2026-10-05", due_time="12:00")
        self.store.add_task("Вебмастер")
        await self.app.handle_update(message("📂 Все задачи"))
        self.assertIn("12:00 · Пост", self.tg.texts()[-1])
        self.assertIn("без даты — 1", self.tg.texts()[-1])
        await self.app.handle_update(press("p:full"))
        self.assertIn("Вебмастер", self.tg.texts()[-1])
        await self.app.handle_update(message("/settings 08:15"))
        self.assertEqual(self.store.setting("plan_time"), "08:15")
        await self.app.handle_update(message("/settings plan 11:00"))
        self.assertEqual(self.store.setting("plan_time"), "11:00")


class ScheduleTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store.mark_day(date(2026, 10, 4), "plan_sent_at")

    def reminder_texts(self, title):
        return [t for t in self.tg.texts() if title in t]

    async def test_reminder_fires_once_and_done(self):
        task = self.store.add_task("Позвонить клиенту", due_date="2026-10-04", due_time="15:00")
        self.clock.set("2026-10-04 14:59")
        await self.app.tick()
        self.assertEqual(self.reminder_texts("Позвонить клиенту"), [])
        self.clock.set("2026-10-04 15:00")
        await self.app.tick()
        await self.app.tick()
        sent = [p for p in self.tg.sent() if "Позвонить клиенту" in p["text"]]
        self.assertEqual(len(sent), 1)
        done = next(b for b in self.buttons(sent[0]) if b.endswith(":done"))
        await self.app.handle_update(press(done))
        self.assertEqual(self.store.task(task.id).status, "done")
        self.assertIn("<s>", self.tg.edits()[-1]["text"])

    async def test_snooze(self):
        self.store.add_task("Позвонить клиенту", due_date="2026-10-04", due_time="15:00")
        self.clock.set("2026-10-04 15:00")
        await self.app.tick()
        snooze = next(b for b in self.buttons(self.tg.sent()[-1]) if b.endswith(":s15"))
        await self.app.handle_update(press(snooze))
        self.assertIn("Напомню в 15:15", self.tg.edits()[-1]["text"])
        self.clock.set("2026-10-04 15:15")
        await self.app.tick()
        self.assertEqual(len(self.reminder_texts("Позвонить клиенту")), 2)

    async def test_heads_up_and_late(self):
        self.store.add_task("Сдать сайт", due_date="2026-10-15", remind_offsets=[2880])
        self.clock.set("2026-10-13 12:00")
        await self.app.fire_reminders(self.clock.now())
        sent = self.tg.texts()[-1]
        self.assertIn("Через 2 дня: <b>Сдать сайт</b>", sent)
        self.assertIn("С опозданием на 2 часа", sent)

    async def test_temporary_failure_keeps_reminder(self):
        self.store.add_task("Позвонить", due_date="2026-10-04", due_time="15:00")
        self.clock.set("2026-10-04 15:00")
        self.tg.fail_with = TelegramError(0, "сеть")
        with self.assertRaises(TelegramError):
            await self.app.fire_reminders(self.clock.now())
        self.assertEqual(len(self.store.due_reminders(self.clock.now())), 1)
        self.tg.fail_with = None
        await self.app.fire_reminders(self.clock.now())
        self.assertEqual(self.store.due_reminders(self.clock.now()), [])

    async def test_morning_plan_once(self):
        self.store.add_task("Отправить расчёт", due_date="2026-10-05", is_main=True)
        self.store.add_task("Вебмастер")
        self.clock.set("2026-10-05 09:29")
        await self.app.tick()
        await self.settle()
        self.assertEqual(self.tg.sent(), [])
        self.clock.set("2026-10-05 09:30")
        await self.app.tick()
        await self.settle()
        await self.app.tick()
        await self.settle()
        plans = [p for p in self.tg.sent() if "Понедельник, 5 октября" in p["text"]]
        self.assertEqual(len(plans), 1)
        self.assertIn("Начни с «Отправить расчёт»", plans[0]["text"])
        self.assertNotIn("Вебмастер", plans[0]["text"])  # задачи без даты утром не мелькают
        self.assertEqual(self.buttons(plans[0]), ["t:1:2026-10-05"])

    async def test_plan_line_from_llm(self):
        self.make_app(FakeLLM([text("С утра — клиент, после обеда — посты. Погнали **за деньгами**!")]))
        self.store.add_task("Отправить расчёт", due_date="2026-10-05", is_main=True)
        await self.app.send_plan(date(2026, 10, 5))
        self.assertIn("Погнали <b>за деньгами</b>!", self.tg.texts()[-1])
        self.assertIn("Отправить расчёт", self.llm.requests[0]["messages"][0]["content"])

    async def test_welcome_once(self):
        self.store.seed(seed.PROJECTS, seed.MEMORIES, seed.TASKS)
        await self.app.startup()
        texts = self.tg.texts()
        self.assertIn("Привет! Я на связи", texts[0])
        self.assertIn("6 задач", texts[0])
        self.assertEqual(len(texts), 1)  # одно приветствие, без уведомления об упрощении
        await self.app.startup()
        self.assertEqual(sum("Привет! Я на связи" in t for t in self.tg.texts()), 1)
        self.assertTrue((Path(self.folder.name) / "heartbeat.json").exists())


if __name__ == "__main__":
    unittest.main()
