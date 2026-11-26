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

import bot
import db
import scheduler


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


class BroadcastPollTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Test')
        db.add_role(self.team, '🎧', 'Звук', 1, plural='Звук', key='sound')
        self.people = []
        for n, tg_id in enumerate((101, 102, 103), start=1):
            pid = db.add_person(self.team, f'P{n}', None, [('sound', True)])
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
            patch.object(bot.bot, 'send_message', self.sender),
            patch.object(bot.bot, 'delete_message', self.delete),
            patch.object(bot, 'notify_team', self.notify),
            patch.object(bot, 'sending_allowed', return_value=True),
        ]
        for p in self.patches:
            p.start()
        bot._answer_lock = asyncio.Lock()
        bot._poll_lock = asyncio.Lock()

    async def _send(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=1000 + len(self.sent))

    def questions(self):
        return [
            (chat_id, text) for chat_id, text, kwargs in self.sent
            if getattr(kwargs.get('reply_markup'), 'inline_keyboard', None)
        ]

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    def assignments(self):
        return {a['role']: a for a in db.assignments_of(self.schedule)}

    async def ask_all(self):
        await bot.ask_everyone(self.schedule)

    async def answer(self, poll, verdict):
        cb = FakeCallback(poll['tg_id'], FakeMessage(poll['message_id']), f'bq:{poll["id"]}:{verdict}')
        await bot.on_poll_answer(cb)
        return cb

    async def test_asks_every_skilled_person_once(self):
        await self.ask_all()
        self.assertEqual(sorted(c for c, _ in self.questions()), [101, 102, 103])
        polls = db.polls_of_schedule(self.schedule)
        self.assertEqual(len(polls), 3)
        self.assertTrue(all(p['status'] == 'pending' for p in polls))

        await self.ask_all()
        self.assertEqual(len(self.questions()), 3)
        self.assertEqual(len(db.polls_of_schedule(self.schedule)), 3)

    async def test_first_yes_takes_slot_and_others_questions_are_deleted(self):
        await self.ask_all()
        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}
        winner = polls[self.people[1]]
        await self.answer(winner, 'yes')

        a = self.assignments()['sound']
        self.assertEqual(a['person_id'], self.people[1])
        self.assertEqual(a['status'], 'confirmed')
        self.assertEqual(db.get_poll(winner['id'])['status'], 'yes')
        self.assertEqual(db.get_poll(polls[self.people[0]]['id'])['status'], 'closed')
        self.assertEqual(db.get_poll(polls[self.people[2]]['id'])['status'], 'closed')
        self.assertEqual(self.delete.await_count, 2)
        self.assertTrue(any('подтвердил' in call.args[1] for call in self.notify.await_args_list))

    async def test_points_go_to_poll_winner_only(self):
        await self.ask_all()
        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}
        await self.answer(polls[self.people[1]], 'yes')

        self.assertEqual(db.month_points(self.team, self.iso), {self.people[1]: 1})

    async def test_late_yes_does_not_take_the_slot(self):
        await self.ask_all()
        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}
        await self.answer(polls[self.people[1]], 'yes')
        late = await self.answer(polls[self.people[2]], 'yes')
        self.assertEqual(late.answers[-1][1], True)  # show_alert
        self.assertEqual(self.assignments()['sound']['person_id'], self.people[1])

    async def test_no_does_not_start_a_replacement_chain(self):
        await self.ask_all()
        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}
        sends_before = len(self.questions())
        cb = await self.answer(polls[self.people[0]], 'no')

        self.assertEqual(db.get_poll(polls[self.people[0]]['id'])['status'], 'no')
        self.assertEqual(len(self.questions()), sends_before)
        self.assertTrue(any('не ставим' in text for text, _ in cb.message.edits))
        # остальные вопросы продолжают ждать ответа
        self.assertEqual(db.get_poll(polls[self.people[1]]['id'])['status'], 'pending')

    async def test_all_declined_marks_slot_vacant(self):
        db.delete_person(self.people[1])
        db.delete_person(self.people[2])
        await self.ask_all()
        poll = db.polls_of_schedule(self.schedule)[0]
        await self.answer(poll, 'no')

        self.assertEqual(self.assignments()['sound']['status'], 'vacant')
        self.assertIsNone(self.assignments()['sound']['person_id'])

    async def test_broadcast_includes_provisional_people(self):
        candidates = scheduler.broadcast_candidates(self.team, 'sound', self.iso)
        self.assertEqual({p['id'] for p in candidates}, set(self.people))

    async def test_two_slots_fill_by_first_two_yeses(self):
        db.update_role(self.team, 'sound', slots=2)
        db.put_assignment(self.schedule, 'sound', 1, self.people[2], 'pending')
        await self.ask_all()
        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}

        await self.answer(polls[self.people[0]], 'yes')
        self.assertEqual(db.get_poll(polls[self.people[1]]['id'])['status'], 'pending')

        await self.answer(polls[self.people[1]], 'yes')
        rows = {a['slot']: a for a in db.assignments_of(self.schedule)}
        self.assertEqual(rows[0]['person_id'], self.people[0])
        self.assertEqual(rows[1]['person_id'], self.people[1])
        self.assertTrue(all(r['status'] == 'confirmed' for r in rows.values()))
        self.assertEqual(db.get_poll(polls[self.people[2]]['id'])['status'], 'closed')

    async def test_lost_main_role_clears_pending_serving_role(self):
        db.add_role(self.team, '🧹', 'Уборка', 1, plural='Уборка', key='clean')
        db.cycle_role_mode(self.team, 'clean')
        db.set_skill(self.people[0], 'clean', True)
        db.put_assignment(self.schedule, 'clean', 0, self.people[0], 'pending')
        await self.ask_all()
        polls = {(p['role'], p['person_id']): p for p in db.polls_of_schedule(self.schedule)}

        await self.answer(polls[('sound', self.people[1])], 'yes')

        clean = next(a for a in db.assignments_of(self.schedule) if a['role'] == 'clean')
        self.assertEqual(clean['status'], 'vacant')
        self.assertIsNone(clean['person_id'])
        self.assertEqual(
            db.get_poll(polls[('clean', self.people[0])]['id'])['status'], 'closed'
        )

    async def test_serving_role_needs_confirmed_main(self):
        db.add_role(self.team, '🧹', 'Уборка', 1, plural='Уборка', key='clean')
        db.cycle_role_mode(self.team, 'clean')
        db.set_skill(self.people[0], 'clean', True)
        await self.ask_all()
        polls = {(p['role'], p['person_id']): p for p in db.polls_of_schedule(self.schedule)}

        clean = await self.answer(polls[('clean', self.people[0])], 'yes')
        self.assertEqual(db.get_poll(polls[('clean', self.people[0])]['id'])['status'], 'pending')
        self.assertTrue(clean.answers[-1][1])  # show_alert

        await self.answer(polls[('sound', self.people[0])], 'yes')
        clean_poll = db.get_poll(polls[('clean', self.people[0])]['id'])
        await self.answer(clean_poll, 'yes')

        clean_row = next(a for a in db.assignments_of(self.schedule) if a['role'] == 'clean')
        self.assertEqual(clean_row['person_id'], self.people[0])
        self.assertEqual(clean_row['status'], 'confirmed')

    async def test_one_person_cannot_take_two_roles(self):
        db.add_role(self.team, '📹', 'Оператор', 1, plural='Оператор', key='camera')
        for pid in self.people[:2]:
            db.set_skill(pid, 'camera', True)
        db.put_assignment(self.schedule, 'camera', 0, self.people[1], 'pending')
        await self.ask_all()
        polls = {(p['role'], p['person_id']): p for p in db.polls_of_schedule(self.schedule)}

        await self.answer(polls[('camera', self.people[0])], 'yes')

        rows = {a['role']: a for a in db.assignments_of(self.schedule)}
        self.assertEqual(rows['camera']['person_id'], self.people[0])
        self.assertEqual(rows['camera']['status'], 'confirmed')
        self.assertEqual(rows['sound']['status'], 'vacant')
        self.assertEqual(db.get_poll(polls[('sound', self.people[0])]['id'])['status'], 'closed')

    async def test_reserved_other_role_blocks_poll_yes(self):
        db.add_role(self.team, '📹', 'Оператор', 1, plural='Оператор', key='camera')
        await self.ask_all()
        db.put_assignment(self.schedule, 'camera', 0, self.people[0], 'pending', reserved=True)
        poll = db.poll_for(self.schedule, 'sound', self.people[0])

        cb = await self.answer(poll, 'yes')

        self.assertEqual(db.get_poll(poll['id'])['status'], 'closed')
        self.assertNotEqual(self.assignments()['sound']['status'], 'confirmed')
        self.assertTrue(any('занят' in text for text, _ in cb.message.edits))

    async def test_manual_assignment_blocks_ans_yes_to_other_role(self):
        db.add_role(self.team, '📹', 'Оператор', 1, plural='Оператор', key='camera')
        db.put_assignment(self.schedule, 'camera', 0, self.people[0], 'pending', reserved=True)
        sound = self.assignments()['sound']

        cb = FakeCallback(101, FakeMessage(0, 'вопрос'), f'ans:{sound["id"]}:yes')
        await bot.on_answer(cb)

        sound = next(a for a in db.assignments_of(self.schedule) if a['role'] == 'sound')
        self.assertNotEqual(sound['status'], 'confirmed')
        self.assertNotEqual(sound['person_id'], self.people[0])
        self.assertTrue(cb.answers[-1][1])  # show_alert

    async def test_serving_role_reservation_does_not_hide_main_role(self):
        db.add_role(self.team, '🧹', 'Уборка', 1, plural='Уборка', key='clean')
        db.cycle_role_mode(self.team, 'clean')
        db.set_skill(self.people[0], 'clean', True)
        db.put_assignment(self.schedule, 'clean', 0, self.people[0], 'pending', reserved=True)

        await self.ask_all()

        self.assertIsNotNone(db.poll_for(self.schedule, 'sound', self.people[0]))
        self.assertEqual(db.poll_for(self.schedule, 'sound', self.people[0])['status'], 'pending')

    async def test_provisional_fill_does_not_close_role_polls(self):
        await self.ask_all()
        await bot._close_role_polls_if_staffed(self.schedule, 'sound')
        self.assertTrue(all(
            p['status'] == 'pending' for p in db.polls_of_schedule(self.schedule)
            if p['role'] == 'sound'
        ))

    async def test_confirmed_fill_closes_role_polls(self):
        await self.ask_all()
        db.put_assignment(self.schedule, 'sound', 0, self.people[0], 'confirmed')
        await bot._close_role_polls_if_staffed(self.schedule, 'sound')
        self.assertTrue(all(
            p['status'] == 'closed' for p in db.polls_of_schedule(self.schedule)
            if p['role'] == 'sound'
        ))

    async def test_static_keyboard_only_after_yes(self):
        await self.ask_all()
        self.assertFalse(any(
            isinstance(kwargs.get('reply_markup'), ReplyKeyboardMarkup)
            for _, _, kwargs in self.sent
        ))

        polls = {p['person_id']: p for p in db.polls_of_schedule(self.schedule)}
        await self.answer(polls[self.people[1]], 'yes')

        self.assertTrue(any(
            isinstance(kwargs.get('reply_markup'), ReplyKeyboardMarkup)
            for _, _, kwargs in self.sent
        ))
        self.assertTrue(db.keyboard_sent(self.people[1]))

    async def test_static_button_marks_no_and_asks_next_one_by_one(self):
        db.create_poll(self.schedule, 'sound', self.people[0])
        msg = FakeIncoming(101)
        await bot._handle_cant_serve(msg)

        poll = db.poll_for(self.schedule, 'sound', self.people[0])
        self.assertEqual(poll['status'], 'no')
        self.assertTrue(msg.answers)
        # вместо отказавшегося бот спросил следующего по одному
        a = self.assignments()['sound']
        self.assertEqual(a['status'], 'pending')
        self.assertIn(a['person_id'], {self.people[1], self.people[2]})
        self.assertTrue(any(c == 102 or c == 103 for c, _ in self.questions()))


class FakeIncoming:
    def __init__(self, tg_id):
        self.from_user = SimpleNamespace(id=tg_id)
        self.chat = SimpleNamespace(type='private')
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


if __name__ == '__main__':
    unittest.main()
