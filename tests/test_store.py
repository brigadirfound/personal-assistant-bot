"""База: задачи, повторы, напоминания и их пересборка."""
import unittest
from datetime import date

from bot import seed
from bot.clock import iso
from bot.store import Store
from tests.fakes import FakeClock


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock("2026-10-04 14:00")
        self.store = Store(":memory:", self.clock)
        self.store.ensure_projects(seed.PROJECTS)

    def fires(self, task_id, fmt="%Y-%m-%d %H:%M"):
        return [self.clock.local(x).strftime(fmt) for x in self.store.pending_reminders(task_id)]

    def test_time_gives_reminder_in_utc(self):
        task = self.store.add_task("Созвон", due_date="2026-10-05", due_time="15:00")
        self.assertEqual([iso(x) for x in self.store.pending_reminders(task.id)], ["2026-10-05T12:00:00Z"])

    def test_date_only_offsets_use_remind_time(self):
        task = self.store.add_task("Сдать сайт", due_date="2026-10-15", remind_offsets=[2880])
        self.assertEqual(self.fires(task.id), ["2026-10-13 10:00"])

    def test_past_moment_gets_no_reminder(self):
        task = self.store.add_task("Утро", due_date="2026-10-04", due_time="09:00")
        self.assertEqual(self.store.pending_reminders(task.id), [])

    def test_complete_and_reopen(self):
        task = self.store.add_task("Звонок", due_date="2026-10-05", due_time="10:00")
        done, following = self.store.complete_task(task.id)
        self.assertEqual((done.status, following), ("done", None))
        self.assertEqual(self.store.pending_reminders(task.id), [])
        self.assertEqual(self.store.done_ids(self.clock.today()), [task.id])
        self.store.reopen_task(task.id)
        self.assertEqual(self.store.task(task.id).status, "open")
        self.assertEqual(self.store.done_ids(self.clock.today()), [])
        self.assertEqual(self.fires(task.id), ["2026-10-05 10:00"])

    def test_recurring_moves_on_and_reopen_restores(self):
        task = self.store.add_task("Отклики", repeat="weekly:mon", due_time="10:00")
        self.assertEqual(task.due_date, "2026-10-05")
        moved, following = self.store.complete_task(task.id)
        self.assertEqual((moved.status, moved.due_date, following), ("open", "2026-10-12", date(2026, 10, 12)))
        self.assertEqual(self.fires(task.id), ["2026-10-12 10:00"])
        self.assertEqual(self.store.reopen_task(task.id).due_date, "2026-10-05")
        self.assertEqual(self.store.done_count(date(2026, 10, 1), date(2026, 10, 4)), 0)

    def test_move_counts_postpone_and_resyncs(self):
        task = self.store.add_task("Пост", due_date="2026-10-05", due_time="12:00")
        moved = self.store.move_task(task.id, "2026-10-06", postpone=True)
        self.assertEqual((moved.postponed, moved.due_time), (1, "12:00"))
        self.assertEqual(self.fires(task.id), ["2026-10-06 12:00"])
        cleared = self.store.move_task(task.id, None)
        self.assertIsNone(cleared.due_time)
        self.assertEqual(self.store.pending_reminders(task.id), [])

    def test_time_added_and_removed(self):
        task = self.store.add_task("Встреча", due_date="2026-10-06")
        self.assertEqual(self.store.pending_reminders(task.id), [])
        task = self.store.update_task(task.id, due_time="11:00")
        self.assertEqual((task.remind_offsets, self.fires(task.id)), ([0], ["2026-10-06 11:00"]))
        task = self.store.update_task(task.id, due_time=None)
        self.assertEqual((task.remind_offsets, self.store.pending_reminders(task.id)), ([], []))

    def test_drop_cancels_reminders(self):
        task = self.store.add_task("Лишнее", due_date="2026-10-05", due_time="10:00")
        self.assertEqual(self.store.drop_task(task.id).status, "dropped")
        self.assertEqual(self.store.pending_reminders(task.id), [])

    def test_due_and_snooze(self):
        task = self.store.add_task("Звонок", due_date="2026-10-04", due_time="14:30")
        self.assertEqual(self.store.due_reminders(self.clock.now()), [])
        self.clock.set("2026-10-04 14:30")
        rows = self.store.due_reminders(self.clock.now())
        self.assertEqual(len(rows), 1)
        self.store.mark_reminder(rows[0]["id"], "sent", 1)
        fire = self.store.snooze(task.id, 15)
        self.assertEqual(self.clock.local(fire).strftime("%H:%M"), "14:45")
        self.clock.set("2026-10-04 14:45")
        self.assertEqual(len(self.store.due_reminders(self.clock.now())), 1)

    def test_reminder_kind(self):
        daily = self.store.add_task("Таблетка", kind="reminder", repeat="daily", due_time="23:00")
        once = self.store.add_task("Выйти из дома", kind="reminder", due_date="2026-10-04", due_time="22:00")
        self.assertEqual(daily.due_date, "2026-10-04")
        self.clock.set("2026-10-04 23:00")
        for row in self.store.due_reminders(self.clock.now()):
            self.store.mark_reminder(row["id"], "sent")
            self.store.reminder_fired(row["task_id"])
        self.assertEqual(self.store.task(daily.id).due_date, "2026-10-05")
        self.assertEqual(self.fires(daily.id), ["2026-10-05 23:00"])
        self.assertEqual(self.store.task(once.id).status, "done")
        self.assertEqual(self.store.done_ids(self.clock.today()), [])  # пинги не считаются делами

    def test_find_project(self):
        find = self.store.find_project
        self.assertEqual(find("сайты")["name"], "Клиенты и сайты")
        self.assertEqual(find("Клиенты")["name"], "Клиенты и сайты")
        self.assertEqual(find("впн")["name"], "VPN")
        self.assertEqual(find("VPN")["name"], "VPN")
        self.assertEqual(find("личное")["name"], "Личное")
        self.assertIsNone(find("игры"))
        self.assertIsNone(find(""))

    def test_pending_is_one_shot(self):
        pending = self.store.add_pending({"op": "drop", "ids": [1]})
        self.assertEqual(self.store.take_pending(pending), {"op": "drop", "ids": [1]})
        self.assertIsNone(self.store.take_pending(pending))

    def test_seed(self):
        self.store.seed(seed.PROJECTS, seed.MEMORIES, seed.TASKS)
        tasks = self.store.open_tasks()
        self.assertEqual(len(tasks), len(seed.TASKS))
        self.assertTrue(all(t.project for t in tasks))
        main = [t for t in tasks if t.is_main]
        self.assertEqual([t.due_date for t in main], ["2026-10-05"])
        domain = next(t for t in tasks if "домен" in t.title)
        self.assertEqual(self.fires(domain.id), ["2026-11-17 10:00", "2026-11-22 10:00"])
        self.assertEqual(len(self.store.memories()), len(seed.MEMORIES))


if __name__ == "__main__":
    unittest.main()
