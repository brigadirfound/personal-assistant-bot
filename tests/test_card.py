"""Карточка дня, счётчики, дневник и фокус недели (16.11.2026)."""
import json
from datetime import date

from bot import counters, seed, views
from bot.agent import Agent
from tests.fakes import FakeLLM, message, press, text, tools
from tests.test_bot import Base

SUNDAY = date(2026, 10, 4)
MONDAY = date(2026, 10, 5)
PAY = "Оплатить по графику кредита 30 000 ₽"


class CountersTest(Base):
    def test_amounts(self):
        cases = {PAY: 30000, "Аренда 25к": 25000, "Вернуть другу 20 тыс.": 20000, "Сервер 350 ₽": 350,
                 "Позвонить в 15": None, "Купить 2 пачки кофе": None}
        for title, amount in cases.items():
            self.assertEqual(counters.amount_of(title), amount, title)

    def test_debt_and_vacation(self):
        seed.apply_counters(self.store)
        self.assertFalse(seed.apply_counters(self.store))
        first = self.store.add_task(PAY, due_date="2026-12-25")
        self.store.add_task(PAY, due_date="2027-02-25")
        self.store.add_task("Провести оплаты")  # без суммы и без слова — не считается
        lines = [text for _, text in counters.lines(self.store, SUNDAY)]
        self.assertEqual(lines, ["💳 Кредит: осталось 60 000 ₽ — следующий платёж 30 000 ₽ — 25 декабря, "
                                 "через 82 дня",
                                 "🏖 До отпуска: 30 апреля 2027 · через 208 дней"])
        self.store.complete_task(first.id)
        self.assertIn("осталось 30 000 ₽", counters.lines(self.store, SUNDAY)[0][1])

    async def test_since_counter_and_reset_by_agent(self):
        self.store.set_setting("llm_mode", "native")
        llm = FakeLLM([tools(("add_counter", {"title": "без сахара", "kind": "since", "emoji": "🍰",
                                              "date": "2026-09-14"})),
                       tools(("update_counter", {"counter_id": "c1", "date": "2026-10-04"}), say="Бывает, держись.")])
        agent = Agent(self.store, llm)
        out = await agent.respond("считай дни без сахара с 14 сентября")
        self.assertIn("🍰 Без сахара: 20 дней · с 14 сентября", out.receipts[0])
        out = await agent.respond("сорвался, съел торт")
        self.assertIn("Без сахара: 0 дней · с 4 октября", out.receipts[0])


class CardTest(Base):
    async def test_card_updates_itself(self):
        self.store.set_setting("llm_mode", "native")
        post = self.store.add_task("Пост", due_date="2026-10-04")
        call = self.store.add_task("Звонок", due_date="2026-10-04")
        await self.app.send_plan(SUNDAY)
        card_id = self.tg.sent()[-1]
        card_message = json.loads(self.store.setting("card"))["id"]
        self.assertIn("📋 Дела</b> · 0 из 2", card_id["text"])
        self.make_app(FakeLLM([tools(("complete_task", {"id": call.id}), say="Есть!")]))
        await self.app.handle_update(message("звонок сделал"))
        edits = [e for e in self.tg.edits() if e["message_id"] == card_message]
        self.assertIn("· 1 из 2", edits[-1]["text"])
        await self.app.handle_update(press(f"t:{post.id}:2026-10-04", message_id=card_message))
        self.assertIn("· 2 из 2", self.tg.edits()[-1]["text"])
        self.assertEqual(self.store.task(post.id).status, "done")

    async def test_old_card_toggle_edits_that_message_and_tracked_card(self):
        task = self.store.add_task("Пост", due_date="2026-10-04")
        await self.app.show_today()
        tracked = json.loads(self.store.setting("card"))["id"]
        await self.app.handle_update(press(f"t:{task.id}:2026-10-04", message_id=42))
        edited = {e["message_id"] for e in self.tg.edits()}
        self.assertEqual(edited, {42, tracked})

    async def test_yesterdays_card_is_left_alone(self):
        self.store.add_task("Пост", due_date="2026-10-04")
        await self.app.show_today()
        self.clock.set("2026-10-05 12:00")
        self.store.add_task("Новое")
        await self.app.refresh_card()
        self.assertEqual(self.tg.edits(), [])

    async def test_morning_diary_question_until_answered(self):
        self.store.add_task("Пост", due_date="2026-10-04")
        await self.app.send_plan(SUNDAY)
        self.assertIn(views.DIARY_MORNING, self.tg.texts()[-1])
        self.assertIn("спросил для дневника", self.store.recent_chat()[-1]["content"])
        self.store.add_journal("выспался, настроение норм")
        text_now, _ = self.app.card_view(SUNDAY, morning=True)
        self.assertNotIn(views.DIARY_MORNING, text_now)
        manual, _ = self.app.card_view(SUNDAY, morning=False)
        self.assertNotIn("📝", manual)

    async def test_counters_in_card(self):
        seed.apply_counters(self.store)
        self.store.add_task(PAY, due_date="2026-12-25")
        await self.app.show_today()
        body = self.tg.texts()[-1]
        self.assertIn("💳 <b>Кредит:</b> осталось 30 000 ₽\n"
                      "<i>следующий платёж 30 000 ₽ — 25 декабря, через 82 дня</i>", body)
        self.assertIn("🏖 <b>До отпуска:</b> 30 апреля 2027 · через 208 дней", body)


class FocusTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock.set("2026-10-05 11:00")
        self.store.set_setting("llm_mode", "native")

    async def test_monday_question_then_one_step_a_day(self):
        await self.app.send_plan(MONDAY)
        self.assertIn(views.FOCUS_NEW, self.tg.texts()[-1])
        self.assertIn("фокус", self.store.recent_chat()[-1]["content"].lower())
        self.make_app(FakeLLM([tools(("set_focus", {"title": "Лендинг", "steps": [
            "Снять 3 видео", "Написать описание страницы", "Запустить рекламу"]}), say="Погнали.")]))
        await self.app.handle_update(message("лендинг"))
        self.assertIn("🎯 <b>Фокус недели: Лендинг</b> · 3 шага\n1. Снять 3 видео\n2. Написать описание страницы\n"
                      "3. Запустить рекламу", self.tg.texts()[-1])
        text_now, markup = self.app.card_view(MONDAY, morning=False)
        self.assertIn("1. 🎯 Снять 3 видео", text_now)
        self.assertIn("<b>🎯 Фокус недели: Лендинг</b>\nШаг на сегодня — №1 в списке.", text_now)
        self.assertNotIn(views.FOCUS_NEW, text_now)
        step = self.store.next_focus_step(self.store.active_focus()["id"])
        self.assertEqual(markup["inline_keyboard"][0][0], {"text": "☐ 1", "callback_data": f"t:{step.id}:2026-10-05"})
        await self.app.handle_update(press(f"t:{step.id}:2026-10-05"))
        text_now, _ = self.app.card_view(MONDAY, morning=False)
        self.assertIn("Шаг на сегодня сделан ✅ Следующий — завтра.", text_now)
        self.assertNotIn("Написать описание", text_now)  # следующий шаг — завтра
        tomorrow, _ = self.app.card_view(date(2026, 10, 6), morning=False)
        self.assertIn("🎯 Написать описание страницы", tomorrow)

    async def test_next_monday_asks_to_continue(self):
        focus = self.store.set_focus("Лендинг", date(2026, 9, 28))
        self.store.add_task("Шаг", focus_id=focus)
        text_now, _ = self.app.card_view(MONDAY, morning=True)
        self.assertIn("Новая неделя — продолжаем или берём новый? Напиши.", text_now)
        self.make_app(FakeLLM([tools(("keep_focus", {})), text("Продолжаем.")]))
        await self.app.handle_update(message("продолжаем"))
        text_now, _ = self.app.card_view(MONDAY, morning=True)
        self.assertNotIn("продолжаем", text_now)
        self.assertIn(views.DIARY_MORNING, text_now)

    async def test_end_focus(self):
        self.store.set_focus("Лендинг", MONDAY)
        self.make_app(FakeLLM([tools(("end_focus", {"result": "done"})), text("Красава, запустил!")]))
        await self.app.handle_update(message("лендинг запущен"))
        self.assertIsNone(self.store.active_focus())
        self.assertIn("🏆 Фокус «Лендинг» сделан!", self.tg.texts()[-1])

    async def test_focus_context_for_model(self):
        focus = self.store.set_focus("Лендинг", MONDAY)
        self.store.add_task("Снять видео", focus_id=focus)
        prompt = Agent(self.store, FakeLLM()).system_prompt("native")
        self.assertIn("Фокус недели: «Лендинг» (неделя с 2026-10-05), шаги:\n#1 · открыт · Снять видео", prompt)


class DiaryTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store.mark_day(SUNDAY, "plan_sent_at")
        self.store.mark_day(MONDAY, "plan_sent_at")

    async def test_night_question_once(self):
        self.clock.set("2026-10-05 01:14")
        await self.app.tick()
        self.assertEqual(self.tg.sent(), [])
        self.clock.set("2026-10-05 01:15")
        await self.app.tick()
        await self.app.tick()
        self.assertEqual(self.tg.texts(), [views.DIARY_NIGHT])
        self.assertIn("Ночью спросил", self.store.recent_chat()[-1]["content"])

    async def test_late_start_and_window(self):
        self.clock.set("2026-10-05 03:40")  # бот лежал в 01:15 — спросит, когда поднимется
        await self.app.tick()
        self.assertEqual(self.tg.texts(), [views.DIARY_NIGHT])
        self.store.db.execute("DELETE FROM days")
        self.store.mark_day(MONDAY, "plan_sent_at")
        self.clock.set("2026-10-05 06:00")
        await self.app.tick()
        self.assertEqual(len(self.tg.texts()), 1)

    async def test_skip_if_already_told(self):
        self.clock.set("2026-10-04 23:50")
        self.store.add_journal("смена тяжёлая, но вывез")
        self.clock.set("2026-10-05 01:15")
        self.assertEqual(self.store.journal_day(), SUNDAY)
        await self.app.tick()
        self.assertEqual(self.tg.sent(), [])

    async def test_answer_goes_to_journal_and_search(self):
        self.store.set_setting("llm_mode", "native")
        self.clock.set("2026-10-05 01:20")
        self.make_app(FakeLLM([
            tools(("journal", {"text": "День норм, думал, что Лендинг надо запускать до декабря"}),
                  say="Записал. Хороший вывод."),
            tools(("search_journal", {"query": "лендинг"})),
            text("4 октября ты решил запускать Лендинг до декабря."),
        ]))
        await self.app.handle_update(message("норм день, думаю лендинг надо до декабря запустить"))
        self.assertEqual([r["day"] for r in self.store.journal_recent()], ["2026-10-04"])
        self.assertIn("📓 Записал в дневник", self.tg.texts()[-1])
        await self.app.handle_update(message("что я решал про лендинг?"))
        found = self.app.llm.requests[2]["messages"][-1]["content"]
        self.assertIn("2026-10-04", found)
        self.assertIn("4 октября ты решил", self.tg.texts()[-1])

    async def test_failed_reply_can_go_to_diary(self):
        from bot.llm import LLMError
        self.make_app(FakeLLM([LLMError("сеть: TimeoutError")]))
        await self.app.handle_update(message("устал, но день хороший"))
        diary = self.buttons(self.tg.sent()[-1])[2]
        await self.app.handle_update(press(diary))
        self.assertEqual(self.store.journal_recent()[0]["text"], "устал, но день хороший")
        self.assertEqual(self.store.open_tasks(), [])


class AllTasksTest(Base):
    async def test_two_weeks_and_later(self):
        self.store.add_task("Скоро", due_date="2026-10-10")
        self.store.add_task("Нескоро", due_date="2026-12-25")
        self.store.add_task("Давно", due_date="2026-09-30")
        await self.app.handle_update(message("📂 Все задачи"))
        body = self.tg.texts()[-1]
        self.assertIn("⏳ Хвосты", body)
        self.assertIn("Скоро", body)
        self.assertNotIn("Нескоро", body)
        self.assertIn("позже — 1", body)
        self.assertEqual(self.buttons(self.tg.sent()[-1]), ["p:full"])


class AdviceTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.store.set_setting("llm_mode", "native")

    async def test_now_button_uses_hint_but_keeps_history_short(self):
        self.store.add_task("Оплатить серверы", due_date="2026-10-04")
        self.make_app(FakeLLM([text("**Сейчас: оплатить серверы**\nЭто 10 минут.\n- Открыть VDSina\n👉 Отметь в карточке.")]))
        await self.app.handle_update(message("🧭 Что сейчас?"))
        asked = self.llm.requests[0]["messages"][-1]["content"]
        self.assertTrue(asked.startswith("[владелец нажал «🧭 Что сейчас?»"))
        self.assertEqual(self.store.recent_chat()[0]["content"], "🧭 Что сейчас?")
        self.assertIn("<b>Сейчас: оплатить серверы</b>\n\nЭто 10 минут.\n• Открыть VDSina", self.tg.texts()[-1])

    async def test_advice_offers_tasks_one_tap(self):
        self.make_app(FakeLLM([tools(("suggest_tasks", {"tasks": [
            {"title": "Записаться на пересдачу", "date": "2026-10-06"}, {"title": "Повторить билеты 1–10"}]}),
            say="**Права — в приоритет**\n- Сначала запись\n👉 Запишись сегодня.")]))
        await self.app.handle_update(message("как лучше подготовиться к правам?"))
        self.assertEqual(len(self.app.llm.requests), 1)  # совет пришёл вместе с предложением — второй круг не нужен
        self.assertEqual(self.store.open_tasks(), [])
        advice, offer = self.tg.sent()[-2:]
        self.assertIn("<b>Права — в приоритет</b>", advice["text"])
        self.assertIn("• Записаться на пересдачу — 6 октября\n• Повторить билеты 1–10", offer["text"])
        add, skip = self.buttons(offer)
        await self.app.handle_update(press(add))
        titles = sorted(t.title for t in self.store.open_tasks())
        self.assertEqual(titles, ["Повторить билеты 1–10", "Записаться на пересдачу"][::-1])
        await self.app.handle_update(press(add))
        self.assertEqual(len(self.store.open_tasks()), 2)  # второй раз не дублирует

    async def test_offer_without_text_gets_second_round(self):
        self.make_app(FakeLLM([tools(("suggest_tasks", {"tasks": [{"title": "Сделать"}]})), text("Вот план.")]))
        await self.app.handle_update(message("что делать с лендинг?"))
        self.assertEqual(len(self.app.llm.requests), 2)
        self.assertIn("Вот план.", self.tg.texts()[-2])


class CardLayoutTest(Base):
    async def test_order_is_stable_when_ticked(self):
        first = self.store.add_task("Первое", due_date="2026-10-04")
        second = self.store.add_task("Второе", due_date="2026-10-04")
        await self.app.show_today()
        before = self.tg.texts()[-1]
        self.store.complete_task(first.id)
        after, markup = self.app.card_view(SUNDAY, morning=False)
        self.assertIn("1. ☐ Первое\n2. ☐ Второе", before)
        self.assertIn("1. ✅ <s>Первое</s>\n2. ☐ Второе", after)
        self.assertEqual([b["text"] for b in markup["inline_keyboard"][0]], ["✅ 1", "☐ 2"])
        self.assertIn(f"t:{second.id}:", markup["inline_keyboard"][0][1]["callback_data"])

    async def test_all_done_is_not_called_empty(self):
        task = self.store.add_task("Пост", due_date="2026-10-04")
        self.store.complete_task(task.id)
        text_now, _ = self.app.card_view(SUNDAY, morning=False)
        self.assertIn("· 1 из 1  ▓▓▓▓▓▓▓▓▓▓", text_now)
        self.assertIn("Всё на сегодня закрыто 🔥", text_now)
        self.assertNotIn("Дел на сегодня нет", text_now)


class WordsTest(Base):
    async def test_silent_journal_gets_words(self):
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([tools(("journal", {"text": "Всё навалилось, очень хреново"})),
                               text("Понимаю, это выбивает. Сегодня можно не отвечать — опора в /sos.")]))
        await self.app.handle_update(message("мне очень хреново, всё навалилось"))
        self.assertEqual(len(self.app.llm.requests), 2)
        reply = self.tg.texts()[-1]
        self.assertIn("Понимаю, это выбивает", reply)
        self.assertIn("📓 Записал в дневник", reply)

    async def test_plain_task_needs_no_second_round(self):
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([tools(("add_task", {"title": "Позвонить", "date": "2026-10-05"}))]))
        await self.app.handle_update(message("завтра позвонить"))
        self.assertEqual(len(self.app.llm.requests), 1)

    def test_bold_heading_gets_blank_line(self):
        self.assertEqual(views.md_to_html("**Вывод**\nтекст\n- пункт"), "<b>Вывод</b>\n\nтекст\n• пункт")
        self.assertEqual(views.md_to_html("**Вывод**\n\nтекст"), "<b>Вывод</b>\n\nтекст")  # не удваивает
        self.assertEqual(views.md_to_html("**А** и **Б**\nтекст"), "<b>А</b> и <b>Б</b>\nтекст")  # не заголовок

    async def test_receipt_for_meeting(self):
        self.store.ensure_projects([("Работа", "💼")])
        task = self.store.add_task("Собеседование с Яной", project_id=self.store.find_project("работа")["id"],
                                   due_date="2026-10-07", due_time="14:00", remind_offsets=[30, 0],
                                   notes="Ссылка в письме на почте.")
        reminders = [self.clock.local(r) for r in self.store.pending_reminders(task.id)]
        self.assertEqual(views.receipt(self.store.task(task.id), reminders, SUNDAY),
                         "<b>Собеседование с Яной</b>\n📅 ср, 7 октября, 14:00 · 💼 Работа\n"
                         "⏰ напомню в 13:30 и в 14:00\n<i>📝 Ссылка в письме на почте.</i>")

    def test_draft_block_is_copyable(self):
        html = views.md_to_html("Клиенту:\n```\nЗдравствуйте! **Сайт** готов.\n- пункт\n```\n**Итог**")
        self.assertEqual(html, "Клиенту:\n<pre>Здравствуйте! **Сайт** готов.\n- пункт</pre>\n<b>Итог</b>")
