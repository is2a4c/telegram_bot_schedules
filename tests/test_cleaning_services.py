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

import app
import assignments
import auto
import db
import scheduler
from notifications import local_now


class IndependentCleaningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.support = db.add_role(self.team, '🧺', 'Поддержка', 2, key='support')
        db.toggle_role_combine(self.team, self.support)
        self.iso = (date.today() + timedelta(days=7)).isoformat()
        self.lead = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.free = db.add_person(self.team, 'Борис', 'boris', [])
        self.other = db.add_person(self.team, 'Вера', None, [])

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_configured_roles_share_one_schedule_and_pending_responsibles(self):
        schedule_id = scheduler.build_draft(self.team, self.iso)
        self.assertEqual(db.get_schedule(self.team, self.iso)['id'], schedule_id)
        self.assertEqual(db.create_schedule(self.team, self.iso), schedule_id)
        rows = db.assignments_of(schedule_id)
        support = [row for row in rows if row['role'] == self.support]
        self.assertEqual(len(support), 2)
        self.assertTrue(all(row['kind'] == 'responsible' for row in support))
        self.assertTrue(all(row['status'] == 'pending' for row in support))
        self.assertEqual(len({row['person_id'] for row in support}), 2)

    def test_combine_role_allows_overlap_without_auto_confirmation(self):
        schedule_id = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(schedule_id)
        sound = next(row for row in rows if row['role'] == self.sound)
        support = [row for row in rows if row['role'] == self.support]
        self.assertIn(sound['person_id'], {row['person_id'] for row in support})
        self.assertTrue(all(row['status'] == 'pending' for row in rows))

    def test_combine_rebuild_preserves_answers_and_never_adds_trainees(self):
        schedule_id = scheduler.build_draft(self.team, self.iso)
        first = next(row for row in db.assignments_of(schedule_id) if row['role'] == self.support)
        db.set_assignment_status(first['id'], 'confirmed')
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(schedule_id)
        self.assertEqual(len([row for row in rows if row['role'] == self.support]), 2)
        self.assertEqual(db.get_assignment(first['id'])['status'], 'confirmed')
        self.assertFalse(any(row['kind'] == 'trainee' and row['role'] == self.support for row in rows))

    def test_frequency_breaks_equal_recency_in_favor_of_less_loaded_person(self):
        often = self.lead
        rare = db.add_person(self.team, 'Редко', None, [(self.sound, 'responsible')])
        for days_ago in (28, 14):
            sid = db.create_schedule(self.team, (date.fromisoformat(self.iso) - timedelta(days=days_ago)).isoformat())
            db.set_schedule_status(sid, 'published')
            db.put_assignment(sid, self.sound, 0, often, 'confirmed')
        old_sid = db.create_schedule(self.team, (date.fromisoformat(self.iso) - timedelta(days=21)).isoformat())
        db.set_schedule_status(old_sid, 'published')
        db.put_assignment(old_sid, self.sound, 0, rare, 'confirmed')

        ranked = scheduler.rank_candidates(self.team, self.sound, self.iso, busy=set())
        self.assertLess(ranked.index(next(p for p in ranked if p['id'] == rare)),
                        ranked.index(next(p for p in ranked if p['id'] == often)))
        self.assertEqual(db.service_totals(self.team, self.iso)[often], 2)
        self.assertEqual(db.service_totals(self.team, self.iso)[rare], 1)

    def test_planned_trainee_is_promoted_without_auto_confirmation(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [(self.sound, 'trainee')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, trainee, 'pending', kind='trainee')
        db.set_active(self.lead, False)

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)
        responsible = next(row for row in rows if row['kind'] == 'responsible')
        self.assertEqual(responsible['person_id'], trainee)
        self.assertEqual(responsible['status'], 'pending')
        self.assertFalse(any(row['kind'] == 'trainee' and row['person_id'] == trainee for row in rows))

    def test_skilled_curator_is_last_resort_and_stays_pending(self):
        curator = db.add_person(self.team, 'Куратор', None, [(self.sound, 'responsible')])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 900 WHERE id = ?', (curator,))
        db.set_team_curator(self.team, 900)
        db.set_active(self.lead, False)

        sid = scheduler.build_draft(self.team, self.iso)
        responsible = next(row for row in db.assignments_of(sid) if row['kind'] == 'responsible')
        self.assertEqual(responsible['person_id'], curator)
        self.assertEqual(responsible['status'], 'pending')

    def test_trainee_skill_is_used_on_first_build_without_existing_trainee_row(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [(self.sound, 'trainee')])
        db.set_active(self.lead, False)
        sid = scheduler.build_draft(self.team, self.iso)
        responsible = next(row for row in db.assignments_of(sid) if row['kind'] == 'responsible')
        self.assertEqual(responsible['person_id'], trainee)
        self.assertEqual(responsible['status'], 'pending')

    def test_combine_never_borrows_curator_from_another_team(self):
        other_team = db.create_team('Другая')
        curator = db.add_person(other_team, 'Чужой куратор', None, [])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 900 WHERE id = ?', (curator,))
        db.set_team_curator(self.team, 900)
        db.set_active(self.free, False)
        db.set_active(self.other, False)
        schedule_id = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(schedule_id)
        self.assertTrue(all(row['person_id'] != curator for row in rows))
        self.assertTrue(all(row['person_id'] in {self.lead, None} for row in rows))

    def test_recency_cannot_be_overridden_by_lifetime_total(self):
        rested = scheduler._priority_score(2, 0, total=100)
        just_served = scheduler._priority_score(0, 0, total=0)
        self.assertGreater(rested, just_served)
        self.assertGreater(
            scheduler._priority_score(3, 0, total=1),
            scheduler._priority_score(3, 0, total=20),
        )

    def test_tg_render_escapes_role_title(self):
        db.update_role(self.team, self.sound, title='Sound & <Mix>', plural='Sound & <Mix>')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        text = scheduler.render(sid, mentions=True)
        self.assertIn('Sound &amp; &lt;Mix&gt;', text)
        self.assertNotIn('Sound & <Mix>', text)

    def test_html_limit_drops_whole_lines_without_breaking_mentions(self):
        line = '<a href="tg://user&id=1">Имя</a> ⏳'
        text = scheduler._limit_post_lines([line] * 1000, mentions=True)
        self.assertEqual(text.count('<a '), text.count('</a>'))
        visible = scheduler.html.unescape(scheduler.re.sub(r'<[^>]+>', '', text))
        self.assertLessEqual(len(visible), 4050)
        self.assertTrue(text.endswith('…'))

    def test_one_trainee_cannot_fill_two_responsible_slots(self):
        db.update_role(self.team, self.sound, slots=2)
        db.set_active(self.lead, False)
        trainee = db.add_person(self.team, 'Стажёр', None, [(self.sound, 'trainee')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, trainee, 'pending', kind='trainee')
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = [row for row in db.assignments_of(sid) if row['kind'] == 'responsible' and row['role'] == self.sound]
        self.assertEqual(len({row['person_id'] for row in rows if row['person_id']}), 1)
        self.assertEqual(sum(row['person_id'] == trainee for row in rows), 1)

    def test_started_service_cannot_be_unlocked_by_clearing_start_time(self):
        today = local_now().date()
        db.set_setting(self.team, 'service_start_time', '00:00')
        self.assertTrue(db.service_started(self.team, today.isoformat()))
        with self.assertRaises(ValueError):
            db.set_service_start(self.team, today.weekday(), None)
        self.assertTrue(db.service_started(self.team, today.isoformat()))

    def test_render_shows_real_statuses_and_hides_empty_trainees(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        db.put_assignment(sid, self.sound, 0, None, 'vacant', kind='trainee')
        text = scheduler.render(sid, draft=False)
        self.assertIn('Аня', text)
        self.assertIn('⏳', text)
        self.assertNotIn('стажёр', text.lower())

        db.set_assignment_status(db.assignments_of(sid)[0]['id'], 'confirmed')
        self.assertIn('✅', scheduler.render(sid, draft=False))

    def test_tg_render_mentions_by_id_and_escapes_name(self):
        with db.conn() as c:
            c.execute("UPDATE people SET tg_id = 123, name = 'Аня <&>' WHERE id = ?", (self.lead,))
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'pending')
        text = scheduler.render(sid, draft=False, mentions=True)
        self.assertIn('<a href="tg://user?id=123">Аня &lt;&amp;&gt;</a>', text)
        self.assertIn('⏳', text)

    def test_tg_render_uses_html_markup_and_single_blank_before_description(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'confirmed')
        db.put_assignment(sid, self.support, 0, self.lead, 'pending')
        db.put_assignment(sid, self.support, 1, self.free, 'pending')
        db.set_schedule_description(sid, 'Детали & <важно>')

        html_text = scheduler.render(sid, draft=False, mentions=True)
        self.assertTrue(html_text.startswith('<b>РАСПИСАНИЕ · '))
        self.assertIn('<b>🎧 Звук</b> • ', html_text)
        self.assertIn('<b>🧺 Поддержка</b>:', html_text)
        self.assertIn('\n\nДетали &amp; &lt;важно&gt;', html_text)
        self.assertNotIn('\n\n\n', html_text)

        plain_text = scheduler.render(sid, draft=False)
        self.assertNotIn('<b>', plain_text)
        self.assertIn('\n\nДетали & <важно>', plain_text)
        self.assertNotIn('\n\n\n', plain_text)


class PublicationWithoutAutoConfirmTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.camera = db.add_role(self.team, '📹', 'Камера', 1, key='camera')
        self.person = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.iso = (date.today() + timedelta(days=7)).isoformat()
        db.set_setting(self.team, 'publish_chat', '-1001')
        self.send_patch = patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=700)))
        self.send_patch.start()
        assignments._publish_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.send_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_autopilot_builds_and_publishes_one_schedule_on_one_lead_timer(self):
        db.add_role(self.team, '🧺', 'Поддержка', 2, key='support')
        db.set_main_service_day(self.team, date.fromisoformat(self.iso).weekday())
        db.set_setting(self.team, 'lead_days', 10)
        with patch('auto.scheduler.nearest_service_date', return_value=self.iso), \
                patch('auto.ask_everyone', new=AsyncMock(return_value=0)), \
                patch('auto.publish_schedule', new=AsyncMock(return_value=True)) as publish, \
                patch('auto.notify_team', new=AsyncMock(return_value=1)):
            created = await auto.create_due_schedules(self.team)
        self.assertEqual(created, [self.iso])
        self.assertIsNotNone(db.get_schedule(self.team, self.iso))
        publish.assert_awaited_once()

    async def test_post_button_confirms_pending_combine_and_enforces_capacity(self):
        support = db.add_role(self.team, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(self.team, support)
        db.delete_role(self.team, self.camera)
        db.delete_role(self.team, self.sound)
        sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, support, 0, self.person, 'pending')
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.person,))
        with patch('assignments._run_volunteer_plan', new=AsyncMock()):
            reply = await assignments.handle_schedule_callback('join', sid, tg_id=501)
            self.assertIn('✅', reply)
            own = db.assignments_of(sid)[0]
            self.assertEqual(own['status'], 'confirmed')
            outsider = db.add_person(self.team, 'Третий', None, [])
            with db.conn() as c:
                c.execute('UPDATE people SET tg_id = 503 WHERE id = ?', (outsider,))
            full = await assignments.handle_schedule_callback('join', sid, tg_id=503)
        self.assertIn('заняты', full)
        self.assertEqual(len(db.assignments_of(sid)), 1)

    async def test_publication_sends_real_question_not_cancel_only_notification(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.person, 'pending')
        db.put_assignment(sid, self.camera, 0, None, 'vacant')
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.person,))
        send = AsyncMock(return_value=SimpleNamespace(message_id=700))
        with patch.object(app.bot, 'send_message', new=send), \
                patch('assignments.sending_allowed', return_value=True), \
                patch('assignments._close_stale_polls', new=AsyncMock()):
            self.assertTrue(await assignments.publish_schedule(sid))
        calls = [call for call in send.await_args_list if call.args[0] == 501]
        self.assertEqual(len(calls), 1)
        self.assertIn('сможешь', calls[0].args[1].lower())
        callbacks = [b.callback_data for row in calls[0].kwargs['reply_markup'].inline_keyboard for b in row]
        self.assertTrue(any(data.startswith('ans:') and data.endswith(':yes') for data in callbacks))
        self.assertIsNotNone(db.assignments_of(sid)[0]['asked_at'])

    async def test_night_publication_defers_question_without_generic_dm(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.person, 'pending')
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (self.person,))
        send = AsyncMock(return_value=SimpleNamespace(message_id=700))
        with patch.object(app.bot, 'send_message', new=send), \
                patch('assignments.sending_allowed', return_value=False), \
                patch('assignments._close_stale_polls', new=AsyncMock()):
            self.assertTrue(await assignments.publish_schedule(sid))
        self.assertFalse(any(call.args[0] == 501 for call in send.await_args_list))
        self.assertIsNone(db.assignments_of(sid)[0]['asked_at'])
        self.assertTrue(db.deferred_questions())

    async def test_publication_does_not_refill_explicitly_vacant_slot(self):
        second = db.add_person(self.team, 'Борис', None, [(self.sound, 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, None, 'vacant')
        db.put_assignment(sid, self.camera, 0, self.person, 'pending')
        with patch('assignments._notify_initial_participants', new=AsyncMock()), \
                patch('assignments._ask_ready_trainees', new=AsyncMock()), \
                patch('assignments._close_stale_polls', new=AsyncMock()):
            self.assertTrue(await assignments.publish_schedule(sid))
        rows = {row['role']: row for row in db.assignments_of(sid)}
        self.assertEqual(rows[self.sound]['status'], 'vacant')
        self.assertIsNone(rows[self.sound]['person_id'])
        self.assertEqual(rows[self.camera]['person_id'], self.person)
        self.assertNotEqual(rows[self.camera]['person_id'], second)

    async def test_publication_keeps_pending_and_publishes_vacancies(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.person, 'pending')
        db.put_assignment(sid, self.camera, 0, None, 'vacant')
        with patch('assignments.ask_everyone', new=AsyncMock(return_value=0)), \
                patch('assignments._notify_initial_participants', new=AsyncMock()), \
                patch('assignments._ask_ready_trainees', new=AsyncMock()), \
                patch('assignments._close_stale_polls', new=AsyncMock()):
            self.assertTrue(await assignments.publish_schedule(sid))

        self.assertEqual(db.get_schedule_by_id(sid)['status'], 'published')
        rows = {row['role']: row for row in db.assignments_of(sid)}
        self.assertEqual(rows[self.sound]['status'], 'pending')
        self.assertEqual(rows[self.camera]['status'], 'vacant')
        self.assertIsNone(rows[self.sound]['asked_at'])


if __name__ == '__main__':
    unittest.main()
