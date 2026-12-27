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
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.types import ReplyKeyboardMarkup

import app
import assignments
import db


class FakeMessage:
    def __init__(self, message_id, text=''):
        self.message_id = message_id
        self.html_text = text
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append((text, kwargs))

    async def edit_reply_markup(self, **kwargs):
        pass


class FakeCallback:
    def __init__(self, tg_id, message, data):
        self.from_user = SimpleNamespace(id=tg_id)
        self.message = message
        self.data = data
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


class AssignmentPollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Test')
        db.add_role(self.team, '🎧', 'Звук', 1, plural='Звук', key='sound')
        self.people = []
        for n, tg_id in enumerate((101, 102, 103), start=1):
            pid = db.add_person(self.team, f'P{n}', None, [('sound', 'responsible')])
            with db.conn() as c:
                c.execute('UPDATE people SET tg_id = ? WHERE id = ?', (tg_id, pid))
            self.people.append(pid)
        self.iso = (date.today() + timedelta(days=3)).isoformat()
        self.schedule = db.create_schedule(self.team, self.iso)
        db.put_assignment(self.schedule, 'sound', 0, self.people[0], 'pending')

        self.sent = []
        self.sender = AsyncMock(side_effect=self._send)
        self.delete = AsyncMock()
        self.notify = AsyncMock()
        self.patches = [
            patch.object(app.bot, 'send_message', self.sender),
            patch.object(app.bot, 'delete_message', self.delete),
            patch.object(assignments, 'notify_team', self.notify),
            patch.object(assignments, 'sending_allowed', return_value=True),
        ]
        for p in self.patches:
            p.start()
        assignments.answer_lock = asyncio.Lock()
        assignments._poll_lock = asyncio.Lock()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def _send(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=1000 + len(self.sent))

    def questions(self):
        return [
            (chat_id, text) for chat_id, text, kwargs in self.sent
            if getattr(kwargs.get('reply_markup'), 'inline_keyboard', None)
        ]

    def assignment(self, role='sound'):
        return next(a for a in db.assignments_of(self.schedule) if a['role'] == role)

    async def answer_assignment(self, assignment_id, verdict, tg_id=101):
        cb = FakeCallback(tg_id, FakeMessage(100, 'вопрос'), f'ans:{assignment_id}:{verdict}')
        await assignments.on_answer(cb)
        return cb

    async def test_asks_only_assigned_person_once(self):
        await assignments.ask_everyone(self.schedule)
        await assignments.ask_everyone(self.schedule)

        self.assertEqual([c for c, _ in self.questions()], [101])
        self.assertEqual(db.polls_of_schedule(self.schedule), [])

    async def test_decline_asks_next_candidate(self):
        await assignments.ask_everyone(self.schedule)
        assignment = self.assignment()

        await self.answer_assignment(assignment['id'], 'no')

        replacement = self.assignment()
        self.assertEqual(replacement['status'], 'pending')
        self.assertIn(replacement['person_id'], self.people[1:])
        self.assertIn(self.people[0], db.declined_people(self.schedule))
        self.assertEqual(len(self.questions()), 2)

    async def test_all_declined_marks_slot_vacant(self):
        db.delete_person(self.people[1])
        db.delete_person(self.people[2])
        await assignments.ask_everyone(self.schedule)

        await self.answer_assignment(self.assignment()['id'], 'no')

        self.assertEqual(self.assignment()['status'], 'vacant')
        self.assertIsNone(self.assignment()['person_id'])

    async def test_trainee_is_asked_only_after_open_responsible_slot_closes(self):
        db.set_skill(self.people[1], 'sound', 'responsible')
        db.set_skill(self.people[1], 'camera', 'trainee')
        db.add_role(self.team, '📹', 'Оператор', 1, plural='Операторы', key='camera')
        db.put_assignment(self.schedule, 'camera', 0, self.people[1], 'pending', kind='trainee')
        lead = self.assignment()

        await assignments.ask_everyone(self.schedule)
        self.assertEqual([c for c, _ in self.questions()], [101])

        await self.answer_assignment(lead['id'], 'yes')
        self.assertEqual([c for c, _ in self.questions()], [101, 102])
        self.assertEqual(db.get_assignment(lead['id'])['status'], 'confirmed')

    async def test_parallel_offers_first_yes_closes_others(self):
        await assignments.offer_candidate(self.schedule, 'sound', 'responsible', self.people[1])
        await assignments.offer_candidate(self.schedule, 'sound', 'responsible', self.people[2])
        polls = db.polls_of_schedule(self.schedule)

        cb = FakeCallback(102, FakeMessage(polls[0]['message_id']), f'bq:{polls[0]["id"]}:yes')
        await assignments.on_poll_answer(cb)

        self.assertEqual(self.assignment()['person_id'], self.people[1])
        self.assertEqual(self.assignment()['status'], 'confirmed')
        self.assertEqual(db.get_poll(polls[1]['id'])['status'], 'closed')

    async def test_late_yes_does_not_take_closed_role(self):
        await assignments.offer_candidate(self.schedule, 'sound', 'responsible', self.people[1])
        await assignments.offer_candidate(self.schedule, 'sound', 'responsible', self.people[2])
        polls = db.polls_of_schedule(self.schedule)
        await assignments.on_poll_answer(
            FakeCallback(102, FakeMessage(polls[0]['message_id']), f'bq:{polls[0]["id"]}:yes')
        )

        late = FakeCallback(103, FakeMessage(polls[1]['message_id']), f'bq:{polls[1]["id"]}:yes')
        await assignments.on_poll_answer(late)

        self.assertEqual(self.assignment()['person_id'], self.people[1])
        self.assertTrue(late.answers[-1][1])

    async def test_one_person_cannot_take_two_roles(self):
        db.add_role(self.team, '📹', 'Оператор', 1, plural='Оператор', key='camera')
        db.set_skill(self.people[0], 'camera', 'responsible')
        db.put_assignment(self.schedule, 'camera', 0, self.people[0], 'pending', reserved=True)
        await assignments.ask_everyone(self.schedule)

        cb = await self.answer_assignment(self.assignment('sound')['id'], 'yes')

        self.assertNotEqual(self.assignment('sound')['status'], 'confirmed')
        self.assertTrue(cb.answers[-1][1])

    async def test_confirmed_person_resets_gap_after_publish(self):
        db.set_schedule_status(self.schedule, 'polling')
        await assignments.offer_candidate(self.schedule, 'sound', 'responsible', self.people[1])
        poll = db.polls_of_schedule(self.schedule)[0]
        await assignments.on_poll_answer(
            FakeCallback(102, FakeMessage(poll['message_id']), f'bq:{poll["id"]}:yes')
        )
        db.set_setting(self.team, 'publish_chat', '-1001')
        await assignments.publish_schedule(self.schedule)

        next_iso = (date.today() + timedelta(days=10)).isoformat()
        gaps = db.service_gaps(self.team, next_iso)
        self.assertEqual(gaps[self.people[1]], 0)
        self.assertEqual(gaps[self.people[0]], 1)

    async def test_static_keyboard_only_after_yes(self):
        await assignments.ask_everyone(self.schedule)
        self.assertFalse(any(
            isinstance(kwargs.get('reply_markup'), ReplyKeyboardMarkup)
            for _, _, kwargs in self.sent
        ))

        row = self.assignment()
        msg = FakeMessage(100, 'вопрос')
        await assignments.on_answer(FakeCallback(self.people[0] and 101, msg, f'ans:{row["id"]}:yes'))

        self.assertFalse(any(
            isinstance(kwargs.get('reply_markup'), ReplyKeyboardMarkup)
            for _, _, kwargs in self.sent
        ))
        edited_text, kwargs = msg.edits[-1]
        self.assertIn('Записал', edited_text)
        buttons = [b for row_b in kwargs['reply_markup'].inline_keyboard for b in row_b]
        self.assertTrue(any(b.callback_data == f'ans:{row["id"]}:no' for b in buttons))

    async def test_static_button_declines_and_asks_next(self):
        await assignments.ask_everyone(self.schedule)
        msg = FakeIncoming(101)
        await assignments._handle_cant_serve(msg)

        replacement = self.assignment()
        self.assertEqual(replacement['status'], 'pending')
        self.assertIn(replacement['person_id'], self.people[1:])
        self.assertTrue(msg.answers)


class FakeIncoming:
    def __init__(self, tg_id):
        self.from_user = SimpleNamespace(id=tg_id)
        self.chat = SimpleNamespace(type='private')
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


if __name__ == '__main__':
    unittest.main()
