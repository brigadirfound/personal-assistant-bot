"""Повторы, разбор дат без нейросети, тексты, настройки, клиенты Telegram и шлюза."""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from bot import quickparse, recurrence as r, views
from bot.clock import get_tz
from bot.config import ConfigError, load_config
from bot.llm import LLM, LLMError, extract_json
from bot.stt import STT, STTError
from bot.telegram import Telegram, TelegramError

TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef123"


class RecurrenceTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(r.normalize("weekly:thu,mon,thu"), "weekly:mon,thu")
        self.assertEqual(r.normalize("every:2w"), "every:14d")
        self.assertEqual(r.normalize(" Monthly:05 "), "monthly:5")
        self.assertEqual(r.normalize("yearly:3-15"), "yearly:03-15")
        for bad in ("weekly:", "weekly:xyz", "monthly:32", "every:0d", "yearly:02-30", "hourly", ""):
            with self.assertRaises(r.RuleError):
                r.normalize(bad)

    def test_next_date(self):
        friday = date(2026, 10, 9)
        self.assertEqual(r.next_date("daily", friday), date(2026, 10, 10))
        self.assertEqual(r.next_date("weekdays", friday), date(2026, 10, 12))
        self.assertEqual(r.next_date("weekly:mon,thu", date(2026, 10, 5)), date(2026, 10, 8))
        self.assertEqual(r.next_date("monthly:31", date(2027, 1, 31)), date(2027, 2, 28))
        self.assertEqual(r.next_date("monthly:last", date(2026, 10, 4)), date(2026, 10, 31))
        self.assertEqual(r.next_date("every:3d", date(2026, 10, 10), anchor=date(2026, 10, 4)), date(2026, 10, 13))
        self.assertEqual(r.next_date("yearly:02-29", date(2026, 10, 4)), date(2027, 2, 28))
        self.assertEqual(r.first_date("weekly:sun", date(2026, 10, 4)), date(2026, 10, 4))

    def test_habit_schedule(self):
        self.assertEqual(r.habit_schedule(None), "daily")
        self.assertEqual(r.habit_schedule("times:3"), "times:3")
        self.assertEqual(r.habit_schedule("weekly:fri,mon"), "weekly:mon,fri")
        for bad in ("times:0", "times:8", "monthly:5", "every:2d"):
            with self.assertRaises(r.RuleError):
                r.habit_schedule(bad)
        self.assertEqual([r.habit_week_target(x) for x in ("daily", "weekdays", "weekly:mon,fri", "times:3")],
                         [7, 5, 2, 3])
        self.assertEqual(r.habit_describe("times:3"), "3 раза в неделю")
        self.assertEqual(r.habit_describe("times:5"), "5 раз в неделю")

    def test_describe(self):
        self.assertEqual(r.describe("weekly:mon"), "по понедельникам")
        self.assertEqual(r.describe("weekly:mon,fri"), "по пн, пт")
        self.assertEqual(r.describe("monthly:15"), "каждое 15-е число")
        self.assertEqual(r.describe("every:14d"), "каждые 2 нед.")
        self.assertEqual(r.describe("yearly:03-15"), "каждый год 15 марта")


class QuickParseTest(unittest.TestCase):
    NOW = datetime(2026, 10, 4, 14, 0, tzinfo=get_tz("Europe/Moscow"))  # воскресенье

    def test_phrases(self):
        cases = [
            ("завтра в 15 созвон с клиентом", "Созвон с клиентом", "2026-10-05", "15:00"),
            ("в пятницу сдать сайт", "Сдать сайт", "2026-10-09", None),
            ("15-го оплатить сервер", "Оплатить сервер", "2026-10-15", None),
            ("до 24 ноября продлить домен", "Продлить домен", "2026-11-24", None),
            ("через 2 часа позвонить маме", "Позвонить маме", "2026-10-04", "16:00"),
            ("напомни купить хлеб", "Купить хлеб", None, None),
            ("в 9 утра пробежка", "Пробежка", "2026-10-05", "09:00"),
            ("в 7 вечера тренировка", "Тренировка", "2026-10-04", "19:00"),
            ("15.10 сдать отчёт", "Сдать отчёт", "2026-10-15", None),
            ("встреча в 15:30", "Встреча", "2026-10-04", "15:30"),
            ("в среду в 10:00 созвон", "Созвон", "2026-10-07", "10:00"),
            ("1 октября оплатить хостинг", "Оплатить хостинг", "2027-10-01", None),
            ("послезавтра забрать посылку", "Забрать посылку", "2026-10-06", None),
            ("через неделю созвон по VPN", "Созвон по VPN", "2026-10-11", None),
            ("купить 2 пачки кофе", "Купить 2 пачки кофе", None, None),
            ("на 15 минут медитация", "На 15 минут медитация", None, None),
        ]
        for phrase, title, day, moment in cases:
            with self.subTest(phrase):
                parsed = quickparse.parse(phrase, self.NOW)
                self.assertEqual((parsed.title, parsed.date, parsed.time), (title, day, moment))


class ViewsTest(unittest.TestCase):
    def test_md_to_html(self):
        self.assertEqual(views.md_to_html("**Важно** <b>"), "<b>Важно</b> &lt;b&gt;")
        self.assertEqual(views.md_to_html("- раз\n- два"), "• раз\n• два")
        self.assertEqual(views.md_to_html("*курсив* и 2*3*4"), "<i>курсив</i> и 2*3*4")

    def test_split_message(self):
        text = "\n".join(f"{i:03d} " + "x" * 96 for i in range(100))
        chunks = views.split_message(text)
        self.assertTrue(all(len(c) <= 4000 for c in chunks))
        self.assertEqual("\n".join(chunks), text)


class ConfigTest(unittest.TestCase):
    def test_env_file_and_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text(f'# комментарий\nTELEGRAM_BOT_TOKEN="{TOKEN}"\nOWNER_ID=42\nLLM_MODEL=m1\n',
                            encoding="utf-8")
            cfg = load_config({"LLM_MODEL": "m2", "OWNER_ID": " "}, env_file=path)
        self.assertEqual((cfg.owner_id, cfg.llm_model, cfg.tz_name), (42, "m2", "Europe/Moscow"))

    def test_errors(self):
        with self.assertRaises(ConfigError):
            load_config({"TELEGRAM_BOT_TOKEN": TOKEN}, env_file="нет-такого-файла")
        with self.assertRaises(ConfigError):
            load_config({"TELEGRAM_BOT_TOKEN": "abc", "OWNER_ID": "1"}, env_file="нет-такого-файла")


class TelegramTest(unittest.TestCase):
    def test_error_without_token(self):
        def transport(url, body, headers, timeout, proxy):
            return 400, b'{"ok": false, "error_code": 400, "description": "Bad Request: chat not found"}'
        with self.assertRaises(TelegramError) as ctx:
            Telegram(TOKEN, transport=transport).call("sendMessage", {"chat_id": 1})
        self.assertEqual(ctx.exception.code, 400)
        self.assertFalse(ctx.exception.temporary)
        self.assertNotIn("ABCDEF", str(ctx.exception))

    def test_network_and_flood(self):
        def down(*args):
            raise TimeoutError("timed out")

        with self.assertRaises(TelegramError) as ctx:
            Telegram(TOKEN, transport=down).call("getMe")
        self.assertTrue(ctx.exception.temporary)

        def flood(*args):
            return 429, b'{"ok": false, "error_code": 429, "description": "Too Many", "parameters": {"retry_after": 7}}'
        with self.assertRaises(TelegramError) as ctx:
            Telegram(TOKEN, transport=flood).call("sendMessage")
        self.assertEqual((ctx.exception.retry_after, ctx.exception.temporary), (7, True))


class LLMTest(unittest.TestCase):
    def test_chat_with_tools(self):
        seen = {}

        def transport(url, body, headers, timeout, proxy):
            seen.update(url=url, body=json.loads(body), headers=headers)
            return 200, json.dumps({"choices": [{"message": {"content": None, "tool_calls": [
                {"id": "x", "type": "function", "function": {"name": "add_task", "arguments": "{\"title\": \"A\"}"}}]}}]}).encode()

        llm = LLM("https://gw/v1", "secret-key", ["m1"], transport=transport)
        reply = llm.chat("sys", [{"role": "user", "content": "hi"}],
                         tools=[{"name": "add_task", "description": "", "parameters": {}}])
        self.assertEqual(seen["url"], "https://gw/v1/chat/completions")
        self.assertEqual(seen["body"]["tools"][0]["type"], "function")
        self.assertEqual(seen["body"]["messages"][0], {"role": "system", "content": "sys"})
        self.assertEqual(seen["headers"]["Authorization"], "Bearer secret-key")
        self.assertEqual((reply.tool_calls[0].name, reply.tool_calls[0].args), ("add_task", {"title": "A"}))

    def test_fallback_model_and_errors(self):
        tried = []

        def transport(url, body, headers, timeout, proxy):
            model = json.loads(body)["model"]
            tried.append(model)
            if model == "main":
                return 503, b'{"error": {"message": "No available accounts"}}'
            return 200, json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

        llm = LLM("https://gw/v1", "secret-key", ["main", "backup"], transport=transport)
        llm.retry_pause = 0
        self.assertEqual(llm.chat("s", []).text, "ok")
        self.assertEqual(tried, ["main", "main", "backup"])  # занятый шлюз получает один повтор
        single = LLM("https://gw/v1", "secret-key", ["main"], transport=transport)
        single.retry_pause = 0
        with self.assertRaises(LLMError) as ctx:
            single.chat("s", [])
        self.assertIn("503 No available accounts", str(ctx.exception))
        self.assertEqual(ctx.exception.status, 503)
        self.assertNotIn("secret-key", str(ctx.exception))

    def test_backup_provider_when_whole_gateway_is_down(self):
        tried = []

        def transport(url, body, headers, timeout, proxy):
            tried.append((url.split("/v1")[0], json.loads(body)["model"], headers["Authorization"]))
            if url.startswith("https://gw"):
                return 404, b'{"error": {"message": "no available channel"}}'
            return 200, json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

        backup = LLM("https://spare/v1", "spare-key", ["s1"], transport=transport)
        llm = LLM("https://gw/v1", "k", ["main", "fallback"], transport=transport, backup=backup)
        self.assertEqual(llm.chat("s", []).text, "ok")
        self.assertEqual(tried, [("https://gw", "main", "Bearer k"), ("https://gw", "fallback", "Bearer k"),
                                 ("https://spare", "s1", "Bearer spare-key")])
        tried.clear()
        llm.chat("s", [])  # основной только что лежал: полчаса сразу к запасному
        self.assertEqual(tried, [("https://spare", "s1", "Bearer spare-key")])
        llm._backup_until = 0
        tried.clear()
        llm.chat("s", [])  # полчаса прошло: снова пробуем основной
        self.assertEqual(tried[0][0], "https://gw")
        # Без запасного и при явном списке моделей — как раньше, только основной шлюз.
        with self.assertRaises(LLMError):
            llm.chat("s", [], models=["main"])
        self.assertIsNone(LLM("https://gw/v1", "k", ["m"], backup=LLM("", "", [])).backup)

    def test_busy_gateway_retried_once(self):
        answers = [(429, b'{"error": {"message": "Concurrency limit exceeded for user"}}'),
                   (200, json.dumps({"choices": [{"message": {"content": "ок"}}]}).encode())]
        llm = LLM("https://gw/v1", "k", ["m"], transport=lambda *args: answers.pop(0))
        llm.retry_pause = 0
        self.assertEqual(llm.chat("s", []).text, "ок")

        def down(*args):
            raise TimeoutError()
        with self.assertRaises(LLMError):
            LLM("https://gw/v1", "k", ["m"], transport=down).chat("s", [])

    def test_responses_api(self):
        seen = {}

        def transport(url, body, headers, timeout, proxy):
            seen.update(url=url, body=json.loads(body))
            return 200, json.dumps({"output": [{"type": "message", "content": [
                {"type": "output_text", "text": "Привет"}]}]}).encode()

        llm = LLM("https://gw/v1", "k", ["m"], api="responses", transport=transport)
        self.assertEqual(llm.chat("sys", [{"role": "user", "content": "hi"}]).text, "Привет")
        self.assertEqual((seen["url"], seen["body"]["instructions"]), ("https://gw/v1/responses", "sys"))

    def test_stt_multipart_and_errors(self):
        seen = {}

        def transport(url, body, headers, timeout, proxy):
            seen.update(url=url, body=body, headers=headers)
            return 200, '{"text": " Завтра в 15 созвон "}'.encode()

        stt = STT("https://api.groq.com/openai/v1", "gsk-secret", "whisper-large-v3-turbo", transport=transport)
        self.assertEqual(stt.transcribe(b"OggS-audio", "voice.ogg", "audio/ogg"), "Завтра в 15 созвон")
        self.assertEqual(seen["url"], "https://api.groq.com/openai/v1/audio/transcriptions")
        self.assertIn(b'name="model"\r\n\r\nwhisper-large-v3-turbo', seen["body"])
        self.assertIn(b'filename="voice.ogg"\r\nContent-Type: audio/ogg\r\n\r\nOggS-audio', seen["body"])
        self.assertTrue(seen["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))

        stt = STT("https://api.groq.com/openai/v1", "gsk-secret", "m",
                  transport=lambda *args: (401, b'{"error": {"message": "Invalid API Key"}}'))
        with self.assertRaises(STTError) as ctx:
            stt.transcribe(b"x")
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn("gsk-secret", str(ctx.exception))
        self.assertFalse(STT("https://api.groq.com/openai/v1", "", "m").enabled)

    def test_extract_json(self):
        self.assertEqual(extract_json('```json\n{"a": "}"}\n```'), {"a": "}"})
        self.assertEqual(extract_json('Вот: {"a": {"b": 1}} и всё'), {"a": {"b": 1}})
        self.assertIsNone(extract_json("просто текст"))


if __name__ == "__main__":
    unittest.main()
