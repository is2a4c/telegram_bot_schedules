import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import assignments
from handlers import schedules as schedules_handler
import db
import scheduler


class AssignmentWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.lead = db.add_person_by_tg_id(self.team, 101)
        self.other = db.add_person_by_tg_id(self.team, 102)
        self.trainee = db.add_person_by_tg_id(self.team, 103)
        db.rename(self.lead, 'Аня')
        db.rename(self.other, 'Борис')
        db.rename(self.trainee, 'Вера')
        db.set_skill(self.lead, self.sound, 'responsible')
        db.set_skill(self.other, self.sound, 'responsible')
        db.set_skill(self.trainee, self.sound, 'trainee')
        db.set_setting(self.team, 'publish_chat', '-100500')
        self.base = date.today() + timedelta(days=7)
        self.iso = self.base.isoformat()
        self.prev_iso = (self.base - timedelta(days=7)).isoformat()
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

    def _publish_past(self, iso, person_id):
        sid = db.create_schedule(self.team, iso)
        db.put_assignment(sid, self.sound, 0, person_id, 'confirmed')
        db.set_schedule_status(sid, 'published')
        return sid

    async def test_assignment_message_mentions_rest_only_for_long_rest(self):
        rested = db.add_person_by_tg_id(self.team, 104)
        db.set_skill(rested, self.sound, 'responsible')
        self._publish_past(self.prev_iso, self.lead)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, rested, 'pending')
        assignment = db.assignments_of(sid)[0]

        self.assertTrue(await assignments.ask_person(assignment['id']))
        text = self.sent[-1][1]
        self.assertIn('Ты назначен ответственным за звук', text)
        self.assertIn('Прошлое событие — без тебя.', text)

        recent = db.add_person_by_tg_id(self.team, 105)
        db.set_skill(recent, self.sound, 'responsible')
        next_iso = (self.base + timedelta(days=7)).isoformat()
        self._publish_past(self.iso, recent)
        sid2 = db.create_schedule(self.team, next_iso)
        db.put_assignment(sid2, self.sound, 0, recent, 'pending')
        current = db.assignments_of(sid2)[0]
        await assignments.ask_person(current['id'])

        recent_text = self.sent[-1][1]
        self.assertNotIn('Последние ', recent_text)
        self.assertNotIn('Прошлое событие', recent_text)

    async def test_publish_keeps_vacancy_and_notifies_actual_participants(self):
        sid = scheduler.build_draft(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, None, 'vacant')
        self.sent.clear()

        self.assertTrue(await assignments.publish_schedule(sid))

        schedule = db.get_schedule_by_id(sid)
        self.assertEqual(schedule['status'], 'published')
        self.assertIsNotNone(schedule['published_message_id'])
        published = db.assignments_of(sid)
        self.assertFalse(any(a['status'] == 'confirmed' and a['source'] == 'auto' for a in published))
        self.assertTrue(any(a['status'] == 'vacant' for a in published if a['kind'] == 'responsible'))
        notified = {chat_id for chat_id, text, _ in self.sent if 'Ты назначен' in text}
        expected = {a['tg_id'] for a in published if a['person_id'] and a['status'] == 'pending'}
        self.assertEqual(notified, expected)
        self.assertTrue(any(chat_id == '-100500' for chat_id, _, _ in self.sent))

    async def test_auto_assigned_lead_stays_pending_and_trainee_is_asked(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.other, 'pending', reserved=True)
        lead_row = db.assignments_of(sid)[0]
        db.put_assignment(sid, self.sound, 0, self.trainee, 'pending', kind='trainee')
        self.sent.clear()

        self.assertTrue(await assignments.publish_schedule(sid))

        texts = [t for chat_id, t, _ in self.sent if chat_id == 102]
        self.assertTrue(any('Ты назначен ответственным' in t for t in texts), texts)
        self.assertFalse(any('автоматически назначен' in t for t in texts), texts)
        self.assertEqual(db.get_assignment(lead_row['id'])['status'], 'pending')
        trainee_texts = [t for chat_id, t, _ in self.sent if chat_id == 103]
        self.assertTrue(any('Ты назначен стажёром' in t for t in trainee_texts), trainee_texts)
        self.assertIsNotNone(db.get_assignment(lead_row['id'])['person_id'])
        trainee = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        self.assertIsNotNone(trainee['asked_at'])

    async def test_silence_escalates_and_first_offer_closes_other_candidates(self):
        db.set_team_curator(self.team, 900)
        candidate = db.add_person_by_tg_id(self.team, 106)
        db.rename(candidate, 'Кандидат')
        db.set_skill(candidate, self.sound, 'responsible')
        self._publish_past(self.prev_iso, self.lead)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.other, 'pending')
        assignment = db.assignments_of(sid)[0]
        db.mark_asked(
            assignment['id'],
            (datetime.now() - timedelta(hours=4)).isoformat(timespec='seconds'),
            777,
        )

        sent = await assignments.escalate_silent_assignments()

        self.assertEqual(sent, 1)
        curator_messages = [x for x in self.sent if x[0] == 900]
        self.assertTrue(curator_messages)
        self.assertIn('Звук', curator_messages[-1][1])
        markup = curator_messages[-1][2]['reply_markup']
        offer_data = next(
            b.callback_data for row in markup.inline_keyboard for b in row
            if str(candidate) in b.callback_data
        )
        _, assignment_id, person_id = offer_data.split(':')
        assignment = db.get_assignment(int(assignment_id))
        self.assertTrue(await assignments.offer_candidate(
            assignment['schedule_id'], assignment['role'], assignment['kind'],
            int(person_id), assignment_id=assignment['id'],
        ))
        second = db.add_person_by_tg_id(self.team, 107)
        db.set_skill(second, self.sound, 'responsible')
        self.assertTrue(await assignments.offer_candidate(
            assignment['schedule_id'], assignment['role'], assignment['kind'],
            second, assignment_id=assignment['id'],
        ))
        polls = [p for p in db.polls_of_schedule(sid) if p['status'] == 'pending']
        self.assertEqual(len(polls), 2)

        class Message:
            message_id = 777
            html_text = 'вопрос'

            async def edit_text(self, *args, **kwargs):
                return None

            async def edit_reply_markup(self, **kwargs):
                return None

        class Callback:
            data = f"bq:{polls[0]['id']}:yes"
            from_user = SimpleNamespace(id=106)
            message = Message()

            async def answer(self, *args, **kwargs):
                return None

        await assignments.on_poll_answer(Callback())

        self.assertEqual(db.get_assignment(assignment['id'])['person_id'], candidate)
        self.assertEqual(db.get_assignment(assignment['id'])['status'], 'confirmed')
        self.assertEqual(db.get_poll(polls[1]['id'])['status'], 'closed')

    async def test_trainee_decline_asks_next_trainee(self):
        lead = db.add_person_by_tg_id(self.team, 108)
        db.set_skill(lead, self.sound, 'responsible')
        trainee = db.add_person_by_tg_id(self.team, 109)
        db.set_skill(trainee, self.sound, 'trainee')
        replacement = db.add_person_by_tg_id(self.team, 110)
        db.set_skill(replacement, self.sound, 'trainee')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, lead, 'confirmed')
        db.put_assignment(sid, self.sound, 0, trainee, 'pending', kind='trainee')
        assignment = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        await assignments.ask_person(assignment['id'])
        cb = SimpleNamespace(
            data=f"ans:{assignment['id']}:no",
            from_user=SimpleNamespace(id=109),
            message=SimpleNamespace(
                message_id=assignment['message_id'],
                html_text='вопрос',
                edit_text=AsyncMock(),
            ),
            answer=AsyncMock(),
        )

        await assignments.on_answer(cb)

        current = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        self.assertEqual(current['status'], 'pending')
        self.assertIn(current['person_id'], {replacement, self.trainee})

    async def test_trainee_can_confirm_even_without_confirmed_lead(self):
        lead = db.add_person_by_tg_id(self.team, 111)
        db.set_skill(lead, self.sound, 'responsible')
        trainee = db.add_person_by_tg_id(self.team, 112)
        db.set_skill(trainee, self.sound, 'trainee')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, lead, 'pending')
        db.put_assignment(sid, self.sound, 0, trainee, 'pending', kind='trainee', reserved=True)
        assignment = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        cb = SimpleNamespace(
            data=f"ans:{assignment['id']}:yes",
            from_user=SimpleNamespace(id=112),
            message=SimpleNamespace(
                message_id=assignment['message_id'],
                html_text='вопрос',
                edit_text=AsyncMock(),
            ),
            answer=AsyncMock(),
        )

        await assignments.on_answer(cb)

        self.assertEqual(db.get_assignment(assignment['id'])['status'], 'confirmed')

    def test_offer_back_button_points_to_schedule_date_and_team(self):
        markup = __import__('keyboards').offer_candidates(
            123, 'sound', 'responsible', [], self.iso, 7
        )
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, f'sc:{self.iso}:7')

    async def test_published_edit_updates_post_and_notifies_affected_people(self):
        sid = scheduler.build_draft(self.team, self.iso)
        await assignments.publish_schedule(sid)
        old_rows = db.assignments_of(sid)
        old_lead = next(a for a in old_rows if a['role'] == self.sound and a['kind'] == 'responsible')
        new_lead = self.other if old_lead['person_id'] != self.other else self.lead
        db.put_assignment(sid, self.sound, 0, new_lead, 'confirmed')
        self.sent.clear()
        self.edits.clear()

        await assignments.sync_published_schedule(sid)

        self.assertTrue(self.edits)
        texts = [text for _, text, _ in self.sent]
        self.assertTrue(any('сняли с расписания' in t for t in texts))
        self.assertTrue(any('включён в расписание' in t for t in texts))

    async def test_sync_without_changes_does_not_duplicate_channel_post(self):
        sid = scheduler.build_draft(self.team, self.iso)
        await assignments.publish_schedule(sid)
        self.sent.clear()
        self.edits.clear()

        self.assertTrue(await assignments.sync_published_schedule(sid))

        self.assertFalse(self.edits)
        self.assertFalse(any(chat_id == '-100500' for chat_id, _, _ in self.sent))

    async def test_trainee_added_manually_notifies_role_leads_with_name(self):
        sid = scheduler.build_draft(self.team, self.iso)
        await assignments.publish_schedule(sid)
        lead_tg = next(
            a['tg_id'] for a in db.assignments_of(sid)
            if a['kind'] == 'responsible' and a['status'] in {'pending', 'confirmed'}
        )
        self.sent.clear()

        await assignments._notify_role_trainee_change(
            db.get_schedule_by_id(sid),
            {'person_id': self.trainee, 'role': self.sound, 'kind': 'trainee'},
            added=True,
        )

        lead_messages = [t for chat_id, t, _ in self.sent if chat_id == lead_tg]
        self.assertTrue(lead_messages)
        self.assertIn('Вера', lead_messages[0])

    async def test_reserving_lead_keeps_trainee_poll_open(self):
        db.set_team_curator(self.team, 900)
        sid = scheduler.build_draft(self.team, self.iso)
        trainee_row = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        self.assertTrue(await assignments.offer_candidate(
            sid, self.sound, 'trainee', self.trainee, assignment_id=trainee_row['id']
        ))

        await schedules_handler.apply_change_person(
            SimpleNamespace(
                data=f'cp:{self.iso}:{self.sound}:responsible:0:{self.other}',
                from_user=SimpleNamespace(id=900),
                message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
                answer=AsyncMock(),
            ),
            SimpleNamespace(get_data=AsyncMock(return_value={'team_id': self.team})),
        )

        polls = [p for p in db.polls_of_schedule(sid) if p['kind'] == 'trainee']
        self.assertEqual([p['status'] for p in polls], ['pending'])

    async def test_reopened_poll_points_to_new_slot(self):
        third = db.add_person_by_tg_id(self.team, 107)
        db.set_skill(third, self.sound, 'responsible')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        for person_id in (self.other, third):
            self.assertTrue(await assignments.offer_candidate(
                sid, self.sound, 'responsible', person_id, assignment_id=db.assignments_of(sid)[0]['id']
            ))
        first_poll, second_poll = db.polls_of_schedule(sid)

        class Message:
            message_id = first_poll['message_id']
            html_text = 'вопрос'

            async def edit_text(self, *args, **kwargs):
                return None

            async def edit_reply_markup(self, **kwargs):
                return None

        await assignments.on_poll_answer(SimpleNamespace(
            data=f"bq:{first_poll['id']}:yes",
            from_user=SimpleNamespace(id=102),
            message=Message(),
            answer=AsyncMock(),
        ))
        self.assertEqual(db.get_poll(second_poll['id'])['status'], 'closed')

        db.put_assignment(sid, self.sound, 1, None, 'vacant')
        self.assertTrue(await assignments.offer_candidate(
            sid, self.sound, 'responsible', third, assignment_id=db.assignments_of(sid)[1]['id']
        ))
        reopened = db.get_poll(second_poll['id'])
        self.assertEqual(reopened['assignment_id'], db.assignments_of(sid)[1]['id'])

    async def test_offer_message_mentions_rest_gap(self):
        self._publish_past(self.prev_iso, self.lead)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.other, 'pending')

        await assignments.offer_candidate(sid, self.sound, 'responsible', self.other)

        offer_text = next(t for chat_id, t, _ in self.sent if chat_id == 102)
        self.assertIn('Прошлое событие — без тебя.', offer_text)

    async def test_poll_decline_records_single_signal(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        await assignments.offer_candidate(sid, self.sound, 'responsible', self.other)
        poll = db.polls_of_schedule(sid)[0]

        await assignments.on_poll_answer(SimpleNamespace(
            data=f"bq:{poll['id']}:no",
            from_user=SimpleNamespace(id=102),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        ))

        declines = [
            s for s in db.signals_for_role(self.team, self.sound)
            if s['kind'] == 'decline' and s['person_id'] == self.other
        ]
        self.assertEqual(len(declines), 1)

    async def test_trainee_poll_does_not_block_responsible_replacement(self):
        third = db.add_person_by_tg_id(self.team, 108)
        db.set_skill(third, self.sound, 'responsible')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, None, 'vacant')
        lead_row = db.assignments_of(sid)[0]
        db.put_assignment(sid, self.sound, 0, self.trainee, 'pending', kind='trainee')
        await assignments.offer_candidate(sid, self.sound, 'responsible', self.other, assignment_id=lead_row['id'])
        await assignments.offer_candidate(sid, self.sound, 'trainee', self.trainee)
        polls = {p['kind']: p for p in db.polls_of_schedule(sid)}

        await assignments.on_poll_answer(SimpleNamespace(
            data=f"bq:{polls['responsible']['id']}:no",
            from_user=SimpleNamespace(id=102),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        ))

        updated_lead = db.get_assignment(lead_row['id'])
        self.assertEqual(updated_lead['status'], 'pending')
        self.assertNotEqual(updated_lead['person_id'], self.other)
        self.assertIsNotNone(updated_lead['asked_at'])
        self.assertEqual(db.get_poll(polls['trainee']['id'])['status'], 'pending')

    async def test_flush_deferred_sends_trainee_poll_instead_of_closing(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'confirmed')
        db.put_assignment(sid, self.sound, 0, self.trainee, 'pending', kind='trainee')
        trainee_row = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        poll_id = db.create_poll(
            sid, self.sound, self.trainee, kind='trainee', assignment_id=trainee_row['id']
        )

        await assignments.flush_deferred_questions()

        self.assertEqual(db.get_poll(poll_id)['status'], 'pending')
        self.assertTrue(any(chat_id == 103 for chat_id, _, _ in self.sent))

    async def test_replacing_person_in_slot_resets_escalation(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.other, 'pending')
        row = db.assignments_of(sid)[0]
        db.mark_asked(row['id'], '2026-01-01T10:00:00', 555)
        db.mark_escalated(row['id'], '2026-01-01T14:00:00')

        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        updated = db.get_assignment(row['id'])

        self.assertIsNone(updated['escalated_at'])
        self.assertIsNone(updated['asked_at'])
        self.assertIsNone(updated['message_id'])


if __name__ == '__main__':
    unittest.main()
