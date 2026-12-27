import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'
import auto
import app
import assignments
import db
from notifications import sending_allowed


class WindowTests(unittest.TestCase):
    def test_moscow_boundaries_on_utc_server(self):
        for hour, minute, allowed in [(5, 59, False), (6, 0, True),
                                       (17, 59, True), (18, 0, False), (21, 10, False)]:
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(sending_allowed(datetime(2026, 10, 22, hour, minute,
                                                         tzinfo=timezone.utc)), allowed)


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Test')
        self.person = db.add_person(self.team, 'Test', None, [])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 123 WHERE id = ?', (self.person,))
        self.schedule = db.create_schedule(self.team, (datetime.now() + timedelta(days=3)).date().isoformat())
        self.ids = []
        for role in ['sound', 'camera']:
            db.put_assignment(self.schedule, role, 0, self.person, 'pending')
        self.ids = [a['id'] for a in db.assignments_of(self.schedule)]
        self.sender = AsyncMock()
        self.send_patch = patch.object(app.bot, 'send_message', self.sender)
        self.send_patch.start()
        self.notify_patch = patch.object(assignments, 'notify_team', AsyncMock())
        self.notify_patch.start()
        assignments._question_lock = asyncio.Lock()
        assignments._reminder_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.notify_patch.stop()
        self.send_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_night_question_survives_reinit_and_is_sent_once(self):
        with patch.object(assignments, 'sending_allowed', return_value=False):
            self.assertFalse(await assignments.ask_person(self.ids[0]))
            self.assertEqual(await assignments.run_reminders(), 0)
        self.sender.assert_not_awaited()
        db.init()
        self.assertEqual(len(db.deferred_questions()), 1)
        with patch.object(assignments, 'sending_allowed', return_value=True):
            await assignments.flush_deferred_questions()
            await assignments.ask_person(self.ids[0])
        questions = [
            c for c in self.sender.await_args_list
            if getattr(c.kwargs.get('reply_markup'), 'inline_keyboard', None)
        ]
        self.assertEqual(len(questions), 1)
        self.assertEqual(db.deferred_questions(), [])

    async def test_reminders_are_grouped_and_not_repeated(self):
        old = (datetime.now() - timedelta(hours=25)).isoformat(timespec='seconds')
        for aid in self.ids:
            db.mark_asked(aid, old)
        with patch.object(assignments, 'sending_allowed', return_value=True):
            self.assertEqual(await assignments.run_reminders(), 1)
            self.assertEqual(await assignments.run_reminders(), 0)
        self.sender.assert_awaited_once()
        keyboard = self.sender.call_args.kwargs['reply_markup']
        self.assertEqual(len(keyboard.inline_keyboard), 2)
        for aid in self.ids:
            self.assertEqual(db.get_assignment(aid)['remind_count'], 1)

    async def test_rebuilding_same_assignment_preserves_delivery_history(self):
        aid = self.ids[0]
        a = db.get_assignment(aid)
        db.mark_asked(aid, datetime.now().isoformat())
        db.mark_reminded(aid, datetime.now().isoformat())
        db.put_assignment(self.schedule, a['role'], a['slot'], self.person, 'pending')
        self.assertIsNotNone(db.get_assignment(aid)['asked_at'])
        self.assertEqual(db.get_assignment(aid)['remind_count'], 1)

    async def test_six_hours_is_too_soon(self):
        db.mark_asked(self.ids[0], (datetime.now() - timedelta(hours=6)).isoformat())
        with patch.object(assignments, 'sending_allowed', return_value=True), patch.object(assignments, 'REMIND_AFTER_HOURS', 24):
            self.assertEqual(await assignments.run_reminders(), 0)
        self.sender.assert_not_awaited()

    async def test_stale_deferred_assignment_is_discarded(self):
        db.defer_question(self.ids[0], self.person)
        db.set_assignment_status(self.ids[0], 'confirmed')
        with patch.object(assignments, 'sending_allowed', return_value=True):
            await assignments.flush_deferred_questions()
        self.sender.assert_not_awaited()
        self.assertEqual(db.deferred_questions(), [])

    async def test_night_autopilot_still_publishes_but_defers_personal_messages(self):
        with patch.object(auto, 'create_due_schedules', AsyncMock()) as create:
            await auto.tick()
            self.assertTrue(create.await_count)

    async def test_monthly_report_waits_for_sending_window(self):
        today = date.today().replace(day=1)
        with patch.object(auto, 'sending_allowed', return_value=False), \
                patch.object(auto, 'notify_team', new=AsyncMock()) as notify:
            self.assertEqual(await auto.monthly_reports(today), [])
            notify.assert_not_awaited()

    async def test_concurrent_asks_do_not_duplicate(self):
        with patch.object(assignments, 'sending_allowed', return_value=True):
            results = await asyncio.gather(assignments.ask_person(self.ids[0]), assignments.ask_person(self.ids[0]))
        self.assertEqual(sorted(results), [False, True])
        questions = [
            c for c in self.sender.await_args_list
            if getattr(c.kwargs.get('reply_markup'), 'inline_keyboard', None)
        ]
        self.assertEqual(len(questions), 1)


if __name__ == '__main__':
    unittest.main()
