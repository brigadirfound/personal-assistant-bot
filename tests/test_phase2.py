"""Голосовые, картинки, ответы на сообщения и обновление базы первого этапа."""
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path

from bot import seed
from bot.agent import Agent
from bot.app import App
from bot.store import SCHEMA, Store
from bot.stt import STTError
from tests.fakes import OWNER, FakeClock, FakeLLM, FakeSTT, message, press, text, tools, voice
from tests.test_bot import Base

SUNDAY = date(2026, 10, 4)


class MigrationTest(unittest.TestCase):
    def test_phase_one_database_is_upgraded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.sqlite3"
            db = sqlite3.connect(path)
            db.executescript(SCHEMA)
            db.execute("INSERT INTO tasks (title, created_at, updated_at) VALUES "
                       "('Старая задача', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z')")
            db.commit()
            db.close()
            store = Store(path, FakeClock())
            self.assertFalse(store.is_new)
            self.assertEqual(store.setting("schema"), "3")
            self.assertIsNone(store.task(1).goal_id)
            self.assertIsNone(store.task(1).focus_id)
            goal_id = store.add_goal("Цель", target=3)
            store.update_task(1, goal_id=goal_id)
            self.assertEqual(store.task(1).goal_id, goal_id)
            store.mark_day(SUNDAY, "week_sent_at")
            store.close()
            Store(path, FakeClock()).close()  # повторное открытие ничего не ломает

    def test_v2_database_gets_counters_journal_and_focus(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v2.sqlite3"
            old = Store(path, FakeClock())
            habit = old.add_habit("Без сахара", "daily")
            old.mark_habit(habit, SUNDAY, "done")
            old.add_task("Оплатить по графику кредита 30 000 ₽", due_date="2026-12-25")
            old.db.execute("ALTER TABLE tasks DROP COLUMN focus_id")
            old.db.execute("ALTER TABLE days DROP COLUMN diary_sent_at")
            for table in ("counters", "journal", "focus"):
                old.db.execute(f"DROP TABLE {table}")
            old.set_setting("schema", 2)
            old.close()
            store = Store(path, FakeClock())
            self.assertEqual(store.setting("schema"), "3")
            self.assertEqual(store.habit_log(habit, SUNDAY, SUNDAY), {"2026-10-04": "done"})  # данные целы
            self.assertIsNone(store.task(1).focus_id)
            focus = store.set_focus("Лендинг", SUNDAY)
            store.add_task("Шаг", focus_id=focus)
            store.add_journal("смена прошла норм")
            store.mark_day(SUNDAY, "diary_sent_at")
            self.assertEqual(store.counters(), [])
            store.close()


class PhotoAndReplyTest(Base):
    def photo(self, caption=None, reply_text=None, quote=None):
        message = {"message_id": 7, "from": {"id": OWNER}, "chat": {"id": OWNER, "type": "private"},
                   "photo": [{"file_id": "small", "width": 90, "height": 160},
                             {"file_id": "big", "width": 720, "height": 1280}]}
        if caption:
            message["caption"] = caption
        if reply_text:
            message["reply_to_message"] = {"message_id": 6, "from": {"id": 1, "is_bot": True}, "text": reply_text}
        if quote:
            message["quote"] = {"text": quote}
        return {"update_id": 9, "message": message}

    async def test_photo_goes_to_model_with_quote(self):
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([text("Жми Unpublish, галочку можно поставить.")]))
        await self.app.handle_update(self.photo(reply_text="1. Снять с публикации lovable\n2. wait-dns",
                                                quote="1. Снять с публикации lovable"))
        self.assertIn(("getFile", {"file_id": "big"}), self.tg.calls)
        content = self.llm.requests[0]["messages"][-1]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("[Это ответ на сообщение: «1. Снять с публикации lovable»]", content[0]["text"])
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertIn("Жми Unpublish", self.tg.texts()[-1])
        self.assertIn("[прислал картинку]", self.store.recent_chat()[0]["content"])

    async def test_photo_without_llm_and_image_document(self):
        await self.app.handle_update(self.photo(caption="что тут"))
        self.assertIn("опиши словами", self.tg.texts()[-1].lower())
        self.make_app(FakeLLM([text("Это скрин из Lovable.")]))
        document = message("")
        del document["message"]["text"]
        document["message"]["document"] = {"file_id": "doc", "mime_type": "image/png", "file_name": "s.png"}
        await self.app.handle_update(document)
        content = self.llm.requests[0]["messages"][-1]["content"]
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))

    async def test_text_reply_context_and_capture_ignores_it(self):
        self.store.set_setting("llm_mode", "native")
        self.make_app(FakeLLM([text("Это про старую копию сайта.")]))
        update = message("а это что вообще?")
        update["message"]["reply_to_message"] = {"message_id": 5, "from": {"id": 1, "is_bot": True},
                                                 "text": "Снять с публикации copy-wonderland-kit.lovable.app"}
        await self.app.handle_update(update)
        sent = self.llm.requests[0]["messages"][-1]["content"]
        self.assertTrue(sent.startswith("[Это ответ на сообщение: «Снять с публикации copy-wonderland-kit"))
        self.make_app(FakeLLM(enabled=False))
        update = message("завтра в 10 оплатить сервер")
        update["message"]["reply_to_message"] = {"message_id": 5, "text": "какой-то текст"}
        await self.app.handle_update(update)
        self.assertIsNotNone(self.store.find_open_by_title("Оплатить сервер"))

    async def test_task_notes_in_context(self):
        self.store.add_task("Снять копию с lovable", notes="Старая копия сайта, поисковики видят её как дубль.")
        prompt = Agent(self.store, FakeLLM()).system_prompt("native")
        self.assertIn("Снять копию с lovable · заметка: Старая копия сайта", prompt)


class VoiceTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for column in ("plan_sent_at", "week_sent_at"):
            self.store.mark_day(SUNDAY, column)

    async def test_voice_goes_to_agent(self):
        self.store.set_setting("llm_mode", "native")
        stt = FakeSTT("Завтра в 15 созвон с клиентом")
        llm = FakeLLM([tools(("add_task", {"title": "Созвон с клиентом", "date": "2026-10-05", "time": "15:00"})),
                       text("Записал.")])
        self.app = App(self.store, self.tg, llm, owner_id=OWNER, data_dir=Path(self.folder.name), stt=stt)
        await self.app.handle_update(voice())
        self.assertEqual(stt.calls[0], (b"OggS-fake-voice", "voice.ogg", "audio/ogg"))
        self.assertIn("🎙 <i>Завтра в 15 созвон с клиентом</i>", self.tg.texts())
        self.assertIsNotNone(self.store.find_open_by_title("Созвон с клиентом"))

    async def test_voice_problems(self):
        await self.app.handle_update(voice())
        self.assertIn("ключ Groq", self.tg.texts()[-1])
        self.app.stt = FakeSTT(STTError("429 busy", 429))
        await self.app.handle_update(voice())
        self.assertIn("занят", self.tg.texts()[-1])
        self.app.stt = FakeSTT("")
        await self.app.handle_update(voice())
        self.assertIn("не расслышал", self.tg.texts()[-1])
        await self.app.handle_update(voice(duration=900))
        self.assertIn("длинновато", self.tg.texts()[-1])



if __name__ == "__main__":
    unittest.main()
