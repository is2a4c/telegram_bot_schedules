import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError

import access
import assignments
import db
from fakes import FakeCallback, FakeMessage


class StabilityRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.role = db.add_role(self.team, '🎧', 'Звук', 2, key='sound')
        self.first = db.add_person(self.team, 'Первый', None, [(self.role, 'responsible')])
        self.second = db.add_person(self.team, 'Второй', None, [(self.role, 'responsible')])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.first,))
            c.execute('UPDATE people SET tg_id = 502 WHERE id = ?', (self.second,))
        self.iso = (date.today() + timedelta(days=3)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        assignments.answer_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_late_send_cannot_mark_reassigned_slot(self):
        db.put_assignment(self.sid, self.role, 0, self.first, 'pending')
        aid = db.assignments_of(self.sid)[0]['id']
        db.place_person(self.sid, self.role, 0, self.second, 'pending')

        marked = db.mark_asked(aid, '2027-01-01T10:00:00', 77, expected_person_id=self.first)
        row = db.get_assignment(aid)
        self.assertFalse(marked)
        self.assertIsNone(row['asked_at'])
        self.assertIsNone(row['message_id'])
        self.assertEqual(row['person_id'], self.second)

    async def test_late_poll_send_cannot_attach_message_to_closed_poll(self):
        poll_id = db.create_poll(self.sid, self.role, self.first)
        db.set_poll_status(poll_id, 'closed')
        self.assertFalse(db.set_poll_message(poll_id, 88, only_pending=True))
        self.assertIsNone(db.get_poll(poll_id)['message_id'])

    async def test_shared_reminder_survives_until_all_its_polls_close(self):
        other_role = db.add_role(self.team, '📹', 'Камера', 1, key='camera')
        first_poll = db.create_poll(self.sid, self.role, self.first)
        second_poll = db.create_poll(self.sid, other_role, self.first)
        db.mark_poll_reminded(first_poll, '2027-01-01T10:00:00', 99)
        db.mark_poll_reminded(second_poll, '2027-01-01T10:00:00', 99)
        with patch('assignments.bot.delete_message', new=AsyncMock()) as delete:
            db.set_poll_status(first_poll, 'closed')
            await assignments._retire_poll_messages(db.get_poll(first_poll))
            self.assertFalse(any(call.args == (501, 99) for call in delete.await_args_list))
            db.set_poll_status(second_poll, 'closed')
            await assignments._retire_poll_messages(db.get_poll(second_poll))
            self.assertTrue(any(call.args == (501, 99) for call in delete.await_args_list))

    async def test_network_edit_error_does_not_send_duplicate(self):
        message = FakeMessage(501, message_id=10)
        message.edit_text = AsyncMock(side_effect=TelegramNetworkError(method=SimpleNamespace(), message='timeout'))
        with patch('assignments.send_with_retry', new=AsyncMock()) as send:
            self.assertFalse(await assignments._safe_edit_message(message, 'Готово'))
            send.assert_not_awaited()

    async def test_missing_message_edit_never_sends_fallback(self):
        error = TelegramBadRequest(method=SimpleNamespace(), message='Bad Request: message to edit not found')
        message = FakeMessage(501, message_id=10)
        message.edit_text = AsyncMock(side_effect=error)
        with patch('assignments.send_with_retry', new=AsyncMock()) as send:
            self.assertFalse(await assignments._safe_edit_message(message, 'Готово'))
            send.assert_not_awaited()

        callback = FakeCallback(501, 'menu')
        callback.message = message
        with patch.object(access.bot, 'send_message', new=AsyncMock()) as send:
            self.assertFalse(await access.safe_edit(callback, 'Экран'))
            send.assert_not_awaited()

    async def test_trainee_decline_is_not_a_responsible_absence(self):
        db.set_skill(self.first, self.role, 'trainee')
        db.put_assignment(self.sid, self.role, 0, self.first, 'pending', kind='trainee')
        aid = db.assignments_of(self.sid)[0]['id']
        assignments._decline_sync_db(db.get_assignment(aid))
        self.assertEqual(db.get_assignment(aid)['status'], 'vacant')
        self.assertNotIn(self.first, db.declined_people(self.sid))
        self.assertFalse(any(
            row['kind'] == 'decline' and row['person_id'] == self.first
            for row in db.signals_for_role(self.team, self.role)
        ))

    async def test_deleting_person_does_not_clear_started_assignment(self):
        today = date.today()
        db.set_setting(self.team, 'service_start_time', '00:00')
        sid = db.create_schedule(self.team, today.isoformat())
        db.put_assignment(sid, self.role, 0, self.first, 'confirmed')
        db.delete_person(self.first)
        self.assertEqual(db.assignments_of(sid)[0]['status'], 'confirmed')

    async def test_deleting_role_preserves_started_assignments_and_historical_polls(self):
        today = date.today()
        db.set_setting(self.team, 'service_start_time', '00:00')
        current_id = db.create_schedule(self.team, today.isoformat())
        past_id = db.create_schedule(self.team, (today - timedelta(days=7)).isoformat())
        db.put_assignment(current_id, self.role, 0, self.first, 'confirmed')
        poll_id = db.create_poll(past_id, self.role, self.first)
        db.delete_role(self.team, self.role)
        self.assertEqual(db.assignments_of(current_id)[0]['person_id'], self.first)
        self.assertIsNotNone(db.get_poll(poll_id))

    async def test_text_confirmation_does_not_confirm_unasked_assignment(self):
        db.put_assignment(self.sid, self.role, 0, self.first, 'pending')
        aid = db.assignments_of(self.sid)[0]['id']
        message = FakeMessage(501, text='ок')
        self.assertTrue(await assignments.try_text_confirmation(message))
        self.assertEqual(db.get_assignment(aid)['status'], 'pending')

    async def test_foreign_poll_click_keeps_owner_keyboard(self):
        poll_id = db.create_poll(self.sid, self.role, self.first)
        db.set_poll_message(poll_id, 55)
        cb = FakeCallback(502, f'bq:{poll_id}:yes')
        cb.message = FakeMessage(502, message_id=55)
        cb.message.edit_text = AsyncMock()
        await assignments.on_poll_answer(cb)
        cb.message.edit_text.assert_not_awaited()
        self.assertEqual(db.get_poll(poll_id)['status'], 'pending')


if __name__ == '__main__':
    unittest.main()
