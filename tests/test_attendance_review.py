import asyncio
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import assignments
import db
import keyboards as kb
import scheduler
from fakes import FakeCallback, FakeMessage, FakeState
from handlers import schedules as schedules_handler
from notifications import local_now


class AttendanceReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 2, key='sound')
        self.pending = db.add_person(self.team, 'Пётр', 'petr', [(self.sound, 'responsible')])
        self.confirmed = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.replacement = db.add_person(self.team, 'Борис', 'boris', [(self.sound, 'responsible')])
        self.iso = local_now().date().isoformat()
        db.set_main_service_day(self.team, local_now().weekday())
        db.set_setting(self.team, 'service_start_time', '00:00')
        db.set_team_curator(self.team, 900)
        db.add_role_curator(self.team, self.sound, 901)
        self.sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(self.sid, 'published')
        db.put_assignment(self.sid, self.sound, 0, self.pending, 'pending')
        db.put_assignment(self.sid, self.sound, 1, self.confirmed, 'confirmed')
        self.pending_id = next(a['id'] for a in db.assignments_of(self.sid) if a['person_id'] == self.pending)
        self.confirmed_id = next(a['id'] for a in db.assignments_of(self.sid) if a['person_id'] == self.confirmed)
        self.sent = []

        async def send(chat_id, text, **kwargs):
            self.sent.append((chat_id, text, kwargs))
            return SimpleNamespace(message_id=700 + len(self.sent))

        self.window_patch = patch('assignments.sending_allowed', return_value=True)
        self.window_patch.start()
        self.send_patch = patch.object(app.bot, 'send_message', side_effect=send)
        self.send_patch.start()
        self.edit_patch = patch.object(app.bot, 'edit_message_text', new=AsyncMock())
        self.edit_patch.start()
        assignments.answer_lock = asyncio.Lock()
        assignments._publish_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.window_patch.stop()
        self.send_patch.stop()
        self.edit_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_started_service_locks_planning_and_selects_next_date(self):
        now = local_now()
        with patch('scheduler.local_now', return_value=now):
            self.assertTrue(scheduler.service_started(self.team, self.iso))
            expected = (now.date() + timedelta(days=7)).isoformat()
            self.assertEqual(scheduler.nearest_service_date(self.team), expected)
            buttons = [b for row in kb.schedule_card(self.team, self.iso).inline_keyboard for b in row]
            self.assertTrue(any(b.callback_data == f'atb:{self.sid}:{self.sound}' for b in buttons))
            self.assertFalse(any((b.callback_data or '').startswith(('mk:', 'ch:', 'pb:')) for b in buttons))
            with self.assertRaises(ValueError):
                scheduler.build_draft(self.team, self.iso)

    async def test_review_goes_only_to_curators_and_only_for_unconfirmed(self):
        await assignments.review_attendance(self.sid)
        self.assertEqual({chat_id for chat_id, _, _ in self.sent}, {900, 901})
        for _, text, kwargs in self.sent:
            buttons = [b for row in kwargs['reply_markup'].inline_keyboard for b in row]
            self.assertIn('Итоги', text)
            self.assertTrue(any('Пётр' in b.text for b in buttons))
            self.assertFalse(any('Аня' in b.text for b in buttons))
            self.assertTrue(any(b.callback_data == f'atd:{self.pending_id}' for b in buttons))
        await assignments.review_attendance(self.sid)
        self.assertEqual(len(self.sent), 2)

    async def test_service_older_than_30_days_does_not_send_questions(self):
        old_iso = (local_now().date() - timedelta(days=31)).isoformat()
        old_sid = db.create_schedule(self.team, old_iso)
        db.set_schedule_status(old_sid, 'published')
        db.put_assignment(old_sid, self.sound, 0, self.pending, 'pending')
        db.add_published_post(old_sid, 'tg', '-1001', '88')
        self.sent.clear()

        with patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()) as edit_post:
            self.assertEqual(await assignments.review_attendance(old_sid), 0)

        self.assertEqual(self.sent, [])
        edit_post.assert_awaited_once()

    async def test_role_curator_marks_served_and_foreign_user_cannot(self):
        foreign = FakeCallback(902, f'atm:{self.pending_id}:yes')
        foreign.message = FakeMessage(902, message_id=55)
        await assignments.on_attendance_mark(foreign)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'pending')
        self.assertTrue(foreign.answers[-1][1])

        cb = FakeCallback(901, f'atm:{self.pending_id}:yes')
        cb.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_mark(cb)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'confirmed')
        self.assertFalse(cb.answers[-1][1])

    async def test_not_served_can_be_replaced_by_actual_person(self):
        no = FakeCallback(901, f'atm:{self.pending_id}:no')
        no.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_mark(no)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'declined')
        rendered = scheduler.render(self.sid)
        self.assertNotIn('Пётр', rendered)
        self.assertIn('Нужен ответственный', rendered)
        card = schedules_handler.card_text(self.team, self.iso)
        self.assertNotIn('Пётр', card)
        stats = db.monthly_stats(self.team, self.iso, self.iso)
        self.assertEqual(
            [(row['person_id'], row['n']) for row in stats['not_served']],
            [(self.pending, 1)],
        )

        choose = FakeCallback(901, f'atp:{self.pending_id}:{self.replacement}')
        choose.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_person(choose)
        row = db.get_assignment(self.pending_id)
        self.assertEqual(row['person_id'], self.replacement)
        self.assertEqual(row['status'], 'confirmed')
        self.assertEqual(row['source'], 'curator')

    async def test_old_curator_controls_cannot_change_started_plan(self):
        state = FakeState({'team_id': self.team})
        confirm = FakeCallback(900, f'cok:{self.pending_id}:{self.team}')
        await schedules_handler.cb_curator_confirm(confirm, state)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'pending')
        booking = FakeCallback(900, f'bp:{self.team}:{self.iso}:{self.sound}:0:{self.replacement}')
        await schedules_handler.cb_reservation(booking, state)
        self.assertEqual(db.get_assignment(self.pending_id)['person_id'], self.pending)

        add = FakeCallback(900, f'tp:{self.iso}:{self.sound}:{self.replacement}:{self.team}')
        await schedules_handler.cb_add_trainee_person(add, state)
        self.assertFalse(any(a['kind'] == 'trainee' for a in db.assignments_of(self.sid)))

        self.assertFalse(await assignments.offer_candidate(
            self.sid, self.sound, 'responsible', self.replacement, assignment_id=self.pending_id,
        ))
        self.assertEqual(db.polls_of_schedule(self.sid), [])

    async def test_attendance_correction_does_not_message_participants(self):
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.pending,))
        cb = FakeCallback(901, f'atm:{self.pending_id}:no')
        cb.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_mark(cb)
        self.assertEqual(self.sent, [])

    async def test_history_opens_started_service_and_summary_has_back(self):
        markup = kb.history_menu(self.team)
        callbacks = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn(f'sc:{self.iso}:{self.team}', callbacks)
        row = db.get_assignment(self.pending_id)
        _, summary = assignments._attendance_summary(row)
        back = summary.inline_keyboard[-1][0].callback_data
        self.assertEqual(back, f'sc:{self.iso}:{self.team}')

    async def test_vacant_slot_accepts_actual_person_and_all_roles_have_results(self):
        db.vacate_assignment(self.pending_id)
        buttons = [b for row in kb.schedule_card(self.team, self.iso).inline_keyboard for b in row]
        self.assertTrue(any(b.callback_data == f'atb:{self.sid}:{self.sound}' for b in buttons))
        back = FakeCallback(901, f'atb:{self.sid}:{self.sound}')
        await assignments.on_attendance_back(back)
        self.assertTrue(any(
            b.callback_data == f'atd:{self.pending_id}'
            for row in back.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard
            for b in row
        ))
        choose = FakeCallback(901, f'atp:{self.pending_id}:{self.replacement}')
        choose.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_person(choose)
        self.assertEqual(db.get_assignment(self.pending_id)['person_id'], self.replacement)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'confirmed')

    async def test_actual_replacement_cannot_duplicate_person(self):
        other = FakeCallback(901, f'atp:{self.confirmed_id}:{self.pending}')
        other.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_person(other)
        self.assertEqual(db.get_assignment(self.confirmed_id)['person_id'], self.confirmed)
        self.assertTrue(other.answers[-1][1])
        self.assertIn('уже', other.answers[-1][0].lower())

    async def test_text_poll_answer_after_start_is_ignored(self):
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.pending,))
        poll_id = db.create_poll(
            self.sid, self.sound, self.pending, assignment_id=self.pending_id,
        )
        message = FakeMessage(501, text='да')
        self.assertTrue(await assignments.try_text_confirmation(message))
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'pending')
        self.assertEqual(db.get_poll(poll_id)['status'], 'pending')

    async def test_future_bookings_do_not_hide_history(self):
        for offset in range(1, 15):
            future = (local_now().date() + timedelta(days=offset)).isoformat()
            db.create_schedule(self.team, future)
        callbacks = [b.callback_data for row in kb.history_menu(self.team).inline_keyboard for b in row]
        self.assertIn(f'sc:{self.iso}:{self.team}', callbacks)
        team_callbacks = [b.callback_data for row in kb.team_card(self.team).inline_keyboard for b in row]
        self.assertIn('history', team_callbacks)

    async def test_pending_dm_buttons_are_cleared_once(self):
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.pending,))
        db.mark_asked(self.pending_id, '2027-01-01T10:00:00', 55)
        with patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()) as edit:
            await assignments.review_attendance(self.sid)
            await assignments.review_attendance(self.sid)
        self.assertEqual(edit.await_count, 1)

    async def test_declined_name_is_not_duplicated_in_actual_post(self):
        no = FakeCallback(901, f'atm:{self.pending_id}:no')
        no.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_mark(no)
        choose = FakeCallback(901, f'atp:{self.confirmed_id}:{self.pending}')
        choose.message = FakeMessage(901, message_id=56)
        await assignments.on_attendance_person(choose)
        text = scheduler.render(self.sid)
        self.assertEqual(text.count('Пётр'), 1)
        self.assertNotIn('❌', text)

    async def test_trainee_not_served_is_hidden_from_actual_post(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [(self.sound, 'trainee')])
        db.put_assignment(self.sid, self.sound, 0, trainee, 'pending', kind='trainee')
        row = next(a for a in db.assignments_of(self.sid) if a['person_id'] == trainee)
        cb = FakeCallback(901, f'atm:{row["id"]}:no')
        cb.message = FakeMessage(901, message_id=55)
        await assignments.on_attendance_mark(cb)
        self.assertEqual(db.get_assignment(row['id'])['status'], 'declined')
        rendered = scheduler.render(self.sid)
        self.assertNotIn('Стажёр', rendered)
        self.assertNotIn('Стажёр', schedules_handler.card_text(self.team, self.iso))
        stats = db.monthly_stats(self.team, self.iso, self.iso)
        self.assertIn(trainee, {row['person_id'] for row in stats['not_served']})

    async def test_attendance_buttons_on_untracked_past_schedule_never_post_to_group(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        past_iso = (local_now().date() - timedelta(days=64)).isoformat()
        sid = db.create_schedule(self.team, past_iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, self.sound, 0, self.pending, 'pending')
        aid = next(a['id'] for a in db.assignments_of(sid) if a['person_id'] == self.pending)

        with patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()), \
                patch.object(app.bot, 'edit_message_text', new=AsyncMock()) as edit_post:
            no = FakeCallback(901, f'atm:{aid}:no')
            no.message = FakeMessage(901, message_id=55)
            await assignments.on_attendance_mark(no)
            choose = FakeCallback(901, f'atp:{aid}:{self.replacement}')
            choose.message = FakeMessage(901, message_id=56)
            await assignments.on_attendance_person(choose)
            sched = db.get_schedule_by_id(sid)
            self.assertIsNone(
                await assignments._send_initial_tg_post(sched, '-1001', 'test')
            )

        self.assertEqual(self.sent, [])
        edit_post.assert_not_awaited()
        self.assertEqual(db.published_posts(sid), [])
        self.assertIsNone(db.get_schedule_by_id(sid)['published_message_id'])
        row = db.get_assignment(aid)
        self.assertEqual(row['person_id'], self.replacement)
        self.assertEqual(row['status'], 'confirmed')

    async def test_sync_and_explicit_republish_never_create_post(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        future_iso = (local_now().date() + timedelta(days=7)).isoformat()
        sid = db.create_schedule(self.team, future_iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, self.sound, 0, self.pending, 'pending')

        self.assertTrue(await assignments.sync_published_schedule(sid))
        self.assertEqual(self.sent, [])
        self.assertEqual(db.published_posts(sid), [])

        self.assertTrue(await assignments.publish_schedule(sid))
        self.assertEqual(self.sent, [])
        self.assertEqual(db.published_posts(sid), [])

    async def test_review_prompts_stop_after_30_days_but_existing_post_can_be_edited(self):
        self.assertEqual(db.service_start_for(self.team, self.iso), '00:00')
        yesterday = (local_now().date() - timedelta(days=1)).isoformat()
        old_iso = (local_now().date() - timedelta(days=31)).isoformat()
        y_sid = db.create_schedule(self.team, yesterday)
        old_sid = db.create_schedule(self.team, old_iso)
        for sid in (y_sid, old_sid):
            db.set_schedule_status(sid, 'published')
        db.put_assignment(y_sid, self.sound, 0, self.pending, 'pending')
        db.put_assignment(old_sid, self.sound, 0, self.pending, 'pending')
        db.add_published_post(y_sid, 'tg', '-1001', 555)
        db.add_published_post(old_sid, 'tg', '-1001', 556)

        with patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()) as rm_buttons:
            self.assertEqual(await assignments.review_attendance(y_sid), 2)
            self.assertEqual({cid for cid, _, _ in self.sent}, {900, 901})
            self.assertTrue(db.get_app_setting(f'attendance_prompt:{y_sid}:{self.sound}:901'))

            self.sent.clear()
            self.assertEqual(await assignments.review_attendance(old_sid), 0)
            self.assertEqual(self.sent, [])
            self.assertFalse(db.get_app_setting(f'attendance_prompt:{old_sid}:{self.sound}:901'))
            self.assertTrue(
                db.get_app_setting(f'attendance_post_buttons_removed:{old_sid}:tg:556')
            )
            self.assertEqual(rm_buttons.await_count, 2)

    async def test_participant_cannot_confirm_after_start(self):
        cb = FakeCallback(501, f'ans:{self.pending_id}:yes')
        cb.message = FakeMessage(501, message_id=55)
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.pending,))
        await assignments.on_answer(cb)
        self.assertEqual(db.get_assignment(self.pending_id)['status'], 'pending')
        self.assertIn('началось', cb.answers[-1][0])


if __name__ == '__main__':
    unittest.main()
