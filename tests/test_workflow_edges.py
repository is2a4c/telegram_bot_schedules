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

import auto
import app
import assignments
from handlers import schedules as schedules_handler
import db
import scheduler


class FakeState:
    def __init__(self, data=None):
        self.data = data or {}

    async def get_data(self):
        return self.data

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.data = {}


class FakeCallback:
    def __init__(self, user_id, data, message_id=1):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.answers = []
        self.message = SimpleNamespace(
            message_id=message_id,
            html_text='текст',
            edit_text=AsyncMock(),
            edit_reply_markup=AsyncMock(),
        )

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))


class WorkflowEdgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.words = db.add_role(self.team, '🔠', 'Слова', 1, key='words')
        self.lead = db.add_person_by_tg_id(self.team, 201)
        self.other = db.add_person_by_tg_id(self.team, 202)
        self.trainee = db.add_person_by_tg_id(self.team, 203)
        self.words_lead = db.add_person_by_tg_id(self.team, 204)
        db.rename(self.lead, 'Аня')
        db.rename(self.other, 'Борис')
        db.rename(self.trainee, 'Вера')
        db.set_skill(self.lead, self.sound, 'responsible')
        db.set_skill(self.other, self.sound, 'responsible')
        db.set_skill(self.words_lead, self.words, 'responsible')
        db.set_skill(self.trainee, self.sound, 'trainee')
        db.set_team_curator(self.team, 900)
        self.iso = (date.today() + timedelta(days=2)).isoformat()
        db.set_main_service_day(self.team, date.fromisoformat(self.iso).weekday())
        self.sent = []
        self.edits = []

        async def send(chat_id, text, **kwargs):
            self.sent.append((chat_id, text, kwargs))
            return SimpleNamespace(message_id=1000 + len(self.sent))

        async def edit(text, chat_id, message_id, **kwargs):
            self.edits.append((chat_id, message_id, text, kwargs))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=send),
            patch.object(app.bot, 'edit_message_text', side_effect=edit),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(assignments, 'sending_allowed', return_value=True),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    def build(self):
        return scheduler.build_draft(self.team, self.iso)

    async def test_auto_publish_due_publishes_once(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        db.set_setting(self.team, 'auto_publish', '1')
        db.set_setting(self.team, 'publish_hours', '24')
        sid = self.build()

        with patch.object(auto, '_hours_left', return_value=0):
            first = await auto.publish_due(self.team)
            second = await auto.publish_due(self.team)

        self.assertEqual(first, [self.iso])
        self.assertEqual(second, [])
        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')

    async def test_manual_publish_after_auto_preview_keeps_assignment_pending(self):
        db.set_setting(self.team, 'auto_publish', '0')
        db.set_setting(self.team, 'publish_hours', '24')
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, None, 'vacant')
        db.put_assignment(sid, self.words, 0, self.words_lead, 'confirmed')

        with patch.object(auto, '_hours_left', return_value=0):
            self.assertEqual(await auto.publish_due(self.team), [self.iso])

        sound_row = next(a for a in db.assignments_of(sid) if a['role'] == self.sound and a['kind'] == 'responsible')
        self.assertEqual(sound_row['status'], 'pending')
        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')
        self.assertTrue(any('Ты назначен ответственным' in t for _, t, _ in self.sent))
        self.assertFalse(any('автоматически назначен' in t for _, t, _ in self.sent))
        with patch.object(auto, '_hours_left', return_value=0):
            self.assertEqual(await auto.publish_due(self.team), [])


    async def test_auto_publish_without_chat_keeps_draft_and_notifies(self):
        db.set_setting(self.team, 'auto_publish', '1')
        db.set_setting(self.team, 'publish_hours', '24')
        sid = self.build()

        with patch.object(auto, '_hours_left', return_value=0):
            first = await auto.publish_due(self.team)

        self.assertEqual(first, [])
        self.assertNotEqual(db.get_schedule_by_id(sid)['status'], 'published')
        notified = {chat_id for chat_id, text, _ in self.sent if 'Ты назначен' in text}
        expected = {a['tg_id'] for a in db.assignments_of(sid) if a['person_id'] and a['status'] == 'pending'}
        self.assertEqual(notified, expected)

    async def test_auto_publish_missing_roles_publishes_vacancy_without_auto_confirm(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        db.set_setting(self.team, 'auto_publish', '1')
        db.set_setting(self.team, 'publish_hours', '24')
        sid = self.build()
        camera = db.add_role(self.team, '📹', 'Оператор', 1, key='camera')
        db.put_assignment(sid, camera, 0, None, 'vacant')
        with patch.object(auto, '_hours_left', return_value=0), \
                patch.object(assignments, 'notify_team', new=AsyncMock()) as notify:
            await auto.publish_due(self.team)
            await auto.publish_due(self.team)

        notify.assert_not_awaited()
        self.assertEqual(db.get_schedule_by_id(sid)['publish_notice_sent'], 0)
        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')
        self.assertTrue(any('📹 Оператор' in text and 'Нужен ответственный' in text for _, text, _ in self.sent))

    async def test_publish_without_chat_keeps_draft_and_notifies(self):
        sid = self.build()

        self.assertFalse(await assignments.publish_schedule(sid))

        schedule = db.get_schedule_by_id(sid)
        self.assertIsNone(schedule['published_message_id'])
        self.assertIsNone(schedule['published_snapshot'])
        expected = {a['tg_id'] for a in db.assignments_of(sid) if a['person_id'] and a['status'] == 'pending'}
        notified = {chat_id for chat_id, text, _ in self.sent if 'Ты назначен' in text}
        self.assertEqual(notified, expected)

    async def test_sync_falls_back_to_new_message_when_post_deleted(self):
        from aiogram.exceptions import TelegramBadRequest

        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        old_message_id = db.get_schedule_by_id(sid)['published_message_id']
        error = TelegramBadRequest(
            method=SimpleNamespace(), message='Bad Request: message to edit not found'
        )
        self.sent.clear()
        with patch.object(app.bot, 'edit_message_text', new=AsyncMock(side_effect=error)):
            db.put_assignment(sid, self.sound, 0, self.other, 'confirmed')
            await assignments.sync_published_schedule(sid)

        self.assertEqual(db.get_schedule_by_id(sid)['published_message_id'], old_message_id)
        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))
        posts = db.published_posts(sid)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['message_id'], str(old_message_id))


    async def test_sync_does_not_send_duplicate_on_transient_edit_error(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        old_message_id = db.get_schedule_by_id(sid)['published_message_id']
        self.sent.clear()
        with patch.object(app.bot, 'edit_message_text', new=AsyncMock(side_effect=RuntimeError('no'))):
            db.put_assignment(sid, self.sound, 0, self.other, 'confirmed')
            self.assertFalse(await assignments.sync_published_schedule(sid))

        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))
        self.assertEqual(db.get_schedule_by_id(sid)['published_message_id'], old_message_id)

    async def test_late_answer_edits_published_post_instead_of_sending_new(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        message_id = db.get_schedule_by_id(sid)['published_message_id']
        trainee_row = next(
            a for a in db.assignments_of(sid)
            if a['role'] == self.sound and a['kind'] == 'trainee'
        )
        self.sent.clear()
        self.edits.clear()

        await assignments.on_answer(FakeCallback(203, f"ans:{trainee_row['id']}:no"))

        self.assertTrue(any(
            chat_id == '-1001' and mid == message_id
            for chat_id, mid, _, _ in self.edits
        ))
        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))

    async def test_description_change_notifies_participants(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        self.sent.clear()
        db.set_schedule_description(sid, 'Новое описание')
        await assignments.sync_published_schedule(sid)

        participants = {a['tg_id'] for a in db.assignments_of(sid) if a['person_id']}
        notified = {chat_id for chat_id, text, _ in self.sent if 'обновлено' in text}
        self.assertEqual(notified, participants)

    async def test_auto_assign_keeps_reservation_and_reports_missing(self):
        camera = db.add_role(self.team, '📹', 'Оператор', 1, key='camera')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending', reserved=True)
        db.put_assignment(sid, camera, 0, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)

        self.assertTrue(any(row['role'] == camera and row['status'] == 'vacant' for row in db.assignments_of(sid)))
        sound_row = next(a for a in db.assignments_of(sid) if a['role'] == self.sound)
        self.assertEqual(sound_row['person_id'], self.lead)

    async def test_add_trainee_checks_permission_and_past_date(self):
        self.build()
        db.add_role_curator(self.team, self.words, 204)
        other_user = FakeCallback(204, f'ta:{self.iso}:{self.sound}')
        await schedules_handler.cb_add_trainee(other_user, FakeState({'team_id': self.team}))
        self.assertTrue(other_user.answers[-1][1])

        past_iso = (date.today() - timedelta(days=1)).isoformat()
        past_sid = db.create_schedule(self.team, past_iso)
        db.put_assignment(past_sid, self.sound, 0, self.lead, 'pending')
        past = FakeCallback(900, f'ta:{past_iso}:{self.sound}')
        await schedules_handler.cb_add_trainee(past, FakeState({'team_id': self.team}))
        self.assertTrue(past.answers[-1][1])

        self.assertTrue(schedules_handler.can_add_trainee(self.team, self.sound, past_sid, 201))
        allowed = FakeCallback(900, f'ta:{self.iso}:{self.sound}')
        await schedules_handler.cb_add_trainee(allowed, FakeState({'team_id': self.team}))
        self.assertFalse(allowed.answers[-1][1])

    async def test_offer_requires_role_curator(self):
        sid = self.build()
        assignment_id = db.assignments_of(sid)[0]['id']
        forbidden = FakeCallback(999, f'of:{assignment_id}:{self.other}')
        await assignments.cb_offer_candidate(forbidden)
        self.assertTrue(forbidden.answers[-1][1])

        db.add_role_curator(self.team, self.sound, 900)
        allowed = FakeCallback(900, f'of:{assignment_id}:{self.other}')
        await assignments.cb_offer_candidate(allowed)
        self.assertFalse(allowed.answers[-1][1])

    async def test_concurrent_asks_and_offers_are_deduplicated(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        assignment = db.assignments_of(sid)[0]

        results = await asyncio.gather(assignments.ask_person(assignment['id']), assignments.ask_person(assignment['id']))
        self.assertEqual(results.count(True), 1)
        offers = await asyncio.gather(
            assignments.offer_candidate(sid, self.sound, 'responsible', self.other),
            assignments.offer_candidate(sid, self.sound, 'responsible', self.other),
        )
        self.assertEqual(offers, [True, True])
        self.assertEqual(len([p for p in db.polls_of_schedule(sid) if p['status'] == 'pending']), 1)

    async def test_send_poll_reminder_keeps_trainee_offer_open(self):
        sid = self.build()
        lead = next(a for a in db.assignments_of(sid) if a['kind'] == 'responsible')
        db.set_assignment_status(lead['id'], 'confirmed')
        await assignments.offer_candidate(sid, self.sound, 'trainee', self.trainee)
        poll = db.polls_of_schedule(sid)[0]

        self.assertTrue(await assignments.send_poll_reminder([poll]))
        self.assertEqual(db.get_poll(poll['id'])['status'], 'pending')

    async def test_multi_slot_offers_are_independent(self):
        db.set_skill(self.words_lead, self.sound, 'responsible')
        db.update_role(self.team, self.sound, slots=2)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        db.put_assignment(sid, self.sound, 1, self.other, 'pending')
        first, second = db.assignments_of(sid)

        await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.other, assignment_id=first['id']
        )
        await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.words_lead, assignment_id=second['id']
        )
        first_poll, second_poll = db.polls_of_schedule(sid)

        await assignments.on_poll_answer(FakeCallback(202, f'bq:{first_poll["id"]}:yes'))
        self.assertEqual(db.get_poll(first_poll['id'])['status'], 'yes')
        self.assertEqual(db.get_poll(second_poll['id'])['status'], 'pending')

        await assignments.on_poll_answer(FakeCallback(204, f'bq:{second_poll["id"]}:yes'))
        self.assertEqual(db.get_assignment(second['id'])['person_id'], self.words_lead)

    async def test_same_person_cannot_be_offered_two_slots_silently(self):
        db.set_skill(self.words_lead, self.sound, 'responsible')
        db.update_role(self.team, self.sound, slots=2)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        db.put_assignment(sid, self.sound, 1, self.other, 'pending')
        first, second = db.assignments_of(sid)

        self.assertTrue(await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.other, assignment_id=first['id']
        ))
        self.assertFalse(await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.other, assignment_id=second['id']
        ))
        self.assertEqual(len(db.polls_of_schedule(sid)), 1)

    async def test_direct_answer_keeps_other_slot_offer_open(self):
        db.set_skill(self.words_lead, self.sound, 'responsible')
        db.update_role(self.team, self.sound, slots=2)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        db.put_assignment(sid, self.sound, 1, self.other, 'pending')
        first, second = db.assignments_of(sid)
        await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.words_lead, assignment_id=second['id']
        )
        poll = db.polls_of_schedule(sid)[0]

        await assignments.on_answer(FakeCallback(201, f'ans:{first["id"]}:yes'))

        self.assertEqual(db.get_poll(poll['id'])['status'], 'pending')
        await assignments.on_poll_answer(FakeCallback(204, f'bq:{poll["id"]}:yes'))
        self.assertEqual(db.get_assignment(second['id'])['person_id'], self.words_lead)

    def test_missing_roles_are_unique(self):
        camera = db.add_role(self.team, '📹', 'Оператор', 2, key='camera')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, camera, 0, None, 'vacant')
        db.put_assignment(sid, camera, 1, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        vacant_roles = {row['role'] for row in db.assignments_of(sid) if row['status'] == 'vacant'}
        self.assertEqual(vacant_roles, {camera})

    async def test_change_person_preserves_trainee_kind(self):
        sid = self.build()
        trainee = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        cb = FakeCallback(
            900, f'cp:{self.iso}:{self.sound}:trainee:{trainee["slot"]}:{self.trainee}'
        )
        state = FakeState({'team_id': self.team})

        await schedules_handler.apply_change_person(cb, state)

        updated = db.get_assignment(trainee['id'])
        self.assertEqual(updated['kind'], 'trainee')

    async def test_rebuild_published_schedule_edits_existing_post(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        cb = FakeCallback(900, f'mk:{self.iso}')
        state = FakeState({'team_id': self.team})
        self.sent.clear()

        await schedules_handler.cb_make(cb, state)

        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))
        self.assertFalse(self.edits)
        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')

        db.put_assignment(sid, self.sound, 0, self.other, 'confirmed')
        cb_change = FakeCallback(900, f'mk:{self.iso}')
        await schedules_handler.cb_make(cb_change, FakeState({'team_id': self.team}))
        self.assertTrue(self.edits)
        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))

    async def test_rebuild_published_with_missing_roles_warns_and_keeps_old_post(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        camera = db.add_role(self.team, '📹', 'Оператор', 1, key='camera')
        db.put_assignment(sid, camera, 0, None, 'vacant')
        self.sent.clear()
        self.edits.clear()

        cb = FakeCallback(900, f'mk:{self.iso}')
        await schedules_handler.cb_make(cb, FakeState({'team_id': self.team}))

        edited_channel_posts = [e for e in self.edits if e[0] == '-1001']
        self.assertTrue(edited_channel_posts)
        self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))
        self.assertTrue(cb.message.edit_text.await_args_list)
        card_text = cb.message.edit_text.await_args_list[-1].args[0]
        self.assertIn('Оператор', card_text)
        self.assertEqual(cb.message.answers if hasattr(cb.message, 'answers') else [], [])
        self.assertIsNotNone(db.get_schedule_by_id(sid)['published_snapshot'])


    async def test_sync_saves_snapshot_when_message_is_not_modified(self):
        import json
        from aiogram.exceptions import TelegramBadRequest

        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        self.sent.clear()
        db.set_service_start(self.team, date.fromisoformat(self.iso).weekday(), '10:00')

        with patch.object(app.bot, 'edit_message_text', new=AsyncMock(
            side_effect=TelegramBadRequest(
                method=SimpleNamespace(), message='Bad Request: message is not modified'
            )
        )):
            self.assertTrue(await assignments.sync_published_schedule(sid))

        saved = json.loads(db.get_schedule_by_id(sid)['published_snapshot'])
        self.assertEqual(saved['service_start'], '10:00')
        self.assertTrue(any('обновлено' in t for _, t, _ in self.sent))

    async def test_sync_republishes_when_channel_post_was_deleted(self):
        from aiogram.exceptions import TelegramBadRequest

        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        self.sent.clear()
        db.set_schedule_description(sid, 'Обновлённое описание')

        with patch.object(app.bot, 'edit_message_text', new=AsyncMock(
            side_effect=TelegramBadRequest(
                method=SimpleNamespace(), message='Bad Request: message to edit not found'
            )
        )):
            await assignments.sync_published_schedule(sid)

        channel_posts = [chat_id for chat_id, _, _ in self.sent if chat_id == '-1001']
        self.assertEqual(channel_posts, [])
        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')


    async def test_clear_reservation_without_schedule_does_not_fail(self):
        self.assertIsNone(db.get_schedule(self.team, self.iso))
        cb = FakeCallback(900, f'bp:{self.team}:{self.iso}:{self.sound}:0:0')

        await schedules_handler.cb_reservation(cb, FakeState({'team_id': self.team}))

        self.assertIn('Расписания ещё нет', cb.message.edit_text.await_args.args[0])
        self.assertEqual(cb.answers[-1], ('Бронь снята', False))

    async def test_offer_rejects_person_already_busy_in_schedule(self):
        sid = self.build()
        words_row = next(a for a in db.assignments_of(sid) if a['role'] == self.words)
        db.set_assignment_status(words_row['id'], 'confirmed')
        self.assertFalse(await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.words_lead
        ))

    async def test_escalation_skips_person_without_tg_id(self):
        sid = db.create_schedule(self.team, self.iso)
        no_tg = db.add_person(self.team, 'Без телеграма', None, [('sound', 'responsible')])
        db.put_assignment(sid, self.sound, 0, no_tg, 'pending')
        from notifications import local_now
        db.mark_asked(
            db.assignments_of(sid)[0]['id'],
            (local_now() - timedelta(hours=5)).isoformat(timespec='seconds'),
        )

        self.assertEqual(await assignments.escalate_silent_assignments(), 0)

    async def test_confirming_offer_replaces_cleared_provisional_slot(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        db.put_assignment(sid, self.words, 0, self.other, 'pending')
        self.assertTrue(await assignments.offer_candidate(
            sid, self.sound, 'responsible', self.other
        ))
        poll = db.polls_of_schedule(sid)[0]

        await assignments.on_poll_answer(FakeCallback(202, f'bq:{poll["id"]}:yes'))

        sound_row = next(a for a in db.assignments_of(sid) if a['role'] == self.sound)
        words_row = next(a for a in db.assignments_of(sid) if a['role'] == self.words)
        self.assertEqual(sound_row['person_id'], self.other)
        self.assertEqual(sound_row['status'], 'confirmed')
        self.assertEqual(words_row['person_id'], self.words_lead)
        self.assertIsNotNone(words_row['asked_at'])

    async def test_concurrent_publish_sends_single_channel_post(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()

        first, second = await asyncio.gather(
            assignments.publish_schedule(sid), assignments.publish_schedule(sid)
        )

        self.assertTrue(first and second)
        channel_posts = [c for c in self.sent if c[0] == '-1001']
        self.assertEqual(len(channel_posts), 1)

    async def test_polls_allow_same_person_for_responsible_and_trainee(self):
        sid = db.create_schedule(self.team, self.iso)
        db.create_poll(sid, self.sound, self.lead, kind='responsible')
        db.create_poll(sid, self.sound, self.lead, kind='trainee')

        self.assertEqual(len(db.polls_of_schedule(sid)), 2)

    async def test_snapshot_detects_slot_swap(self):
        db.update_role(self.team, self.sound, slots=2)
        db.set_skill(self.words_lead, self.sound, 'responsible')
        db.set_setting(self.team, 'publish_chat', '-1001')
        sid = self.build()
        await assignments.publish_schedule(sid)
        self.sent.clear()
        self.edits.clear()

        rows = sorted(
            [a for a in db.assignments_of(sid) if a['kind'] == 'responsible'],
            key=lambda a: a['slot'],
        )
        first, second = rows[0]['person_id'], rows[1]['person_id']
        db.put_assignment(sid, self.sound, 0, second, 'confirmed')
        db.put_assignment(sid, self.sound, 1, first, 'confirmed')

        self.assertTrue(await assignments.sync_published_schedule(sid))
        self.assertTrue(self.edits)
        self.assertTrue(any('перевели' in t for _, t, _ in self.sent))

    async def test_autopilot_restart_does_not_rebuild_partially_asked_draft(self):
        db.set_setting(self.team, 'publish_chat', '-1001')
        db.set_setting(self.team, 'service_days', str(date.fromisoformat(self.iso).weekday()))
        sid = self.build()
        sound_row = next(
            a for a in db.assignments_of(sid)
            if a['role'] == self.sound and a['kind'] == 'responsible'
        )
        self.assertEqual(sound_row['person_id'], self.lead)
        await assignments.ask_person(sound_row['id'])

        rested = db.add_person_by_tg_id(self.team, 205)
        db.rename(rested, 'Отдохнувший')
        db.set_skill(rested, self.sound, 'responsible')
        past = db.create_schedule(self.team, (date.today() - timedelta(days=7)).isoformat())
        db.put_assignment(past, self.sound, 0, self.lead, 'confirmed')
        db.set_schedule_status(past, 'published')
        self.sent.clear()

        with patch.object(auto, '_hours_left', return_value=72):
            created = await auto.create_due_schedules(self.team)

        self.assertEqual(created, [self.iso])
        updated = db.get_assignment(sound_row['id'])
        self.assertEqual(updated['person_id'], self.lead)
        self.assertFalse(any(chat_id == rested and 'Ты назначен' in t for chat_id, t, _ in self.sent))
        self.assertFalse(any(chat_id == self.lead for chat_id, _, _ in self.sent))

    async def test_change_person_rejects_already_busy_person(self):
        sid = self.build()
        words_row = next(a for a in db.assignments_of(sid) if a['role'] == self.words)
        db.set_assignment_status(words_row['id'], 'confirmed')
        cb = FakeCallback(900, f'cp:{self.iso}:{self.sound}:responsible:0:{self.words_lead}')
        await schedules_handler.apply_change_person(cb, FakeState({'team_id': self.team}))

        self.assertTrue(cb.answers[-1][1])
        self.assertIn('уже занят', cb.answers[-1][0])

    async def test_combine_role_allows_person_busy_on_other_role(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'confirmed')
        db.set_skill(self.lead, self.words, 'responsible')
        sched = db.get_schedule_by_id(sid)

        self.assertIsNotNone(assignments.busy_conflict(sched, self.words, self.lead))
        db.toggle_role_combine(self.team, self.words)
        self.assertIsNone(assignments.busy_conflict(sched, self.words, self.lead))

    async def test_change_person_does_not_create_reservation(self):
        sid = self.build()
        build_rows = db.assignments_of(sid)
        sound_row = next(
            a for a in build_rows
            if a['role'] == self.sound and a['kind'] == 'responsible'
        )
        replacement = next(
            a for a in build_rows
            if a['role'] == self.words and a['kind'] == 'responsible'
        )
        new_person = replacement['person_id'] if replacement['person_id'] != sound_row['person_id'] else self.lead
        db.delete_role(self.team, self.words)
        cb = FakeCallback(900, f'cp:{self.iso}:{self.sound}:responsible:0:{new_person}')
        await schedules_handler.apply_change_person(cb, FakeState({'team_id': self.team}))

        updated = next(
            a for a in db.assignments_of(sid)
            if a['role'] == self.sound and a['kind'] == 'responsible'
        )
        self.assertEqual(updated['person_id'], new_person)
        self.assertEqual(updated['reserved'], 0)
        self.assertEqual(updated['status'], 'pending')


if __name__ == '__main__':
    unittest.main()
