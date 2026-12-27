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

import assignments
import db


class SecurityAssignmentsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 2, key='sound')
        self.iso = (date.today() + timedelta(days=7)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        self.victim_tg = 4101
        self.victim_id = db.add_person_by_tg_id(self.team, self.victim_tg)
        db.rename(self.victim_id, 'Макс')
        db.update_identity(self.victim_id, 'Макс', 'max_nick')
        db.set_skill(self.victim_id, self.sound, 'responsible')
        db.put_assignment(self.sid, self.sound, 0, self.victim_id, 'pending')
        db.save_publication(self.sid, '-100900', 777, '{}')

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def _assignment_of(self, person_id: int):
        return next(
            (a for a in db.assignments_of(self.sid) if a['person_id'] == person_id), None
        )

    async def test_max_volunteer_matching_name_and_username_does_not_impersonate_victim(self):
        people_before = len(db.all_people(self.team))
        reply, plan = assignments._volunteer_db(
            'join', self.sid, 'max', None, 'max_nick', 'Макс', max_user_id='555',
        )
        self.assertIn('✅', reply)
        self.assertIsNotNone(plan)
        attacker = db.get_person_by_max_user_id('555')
        self.assertIsNotNone(attacker)
        self.assertNotEqual(attacker['id'], self.victim_id)
        self.assertEqual(attacker['team_id'], self.team)
        self.assertIsNone(attacker['tg_id'])
        self.assertIsNone(attacker['username'])
        self.assertEqual(plan['person_id'], attacker['id'])
        self.assertEqual(len(db.all_people(self.team)), people_before + 1)

        victim = db.get_person(self.victim_id)
        self.assertEqual(victim['tg_id'], self.victim_tg)
        victim_row = self._assignment_of(self.victim_id)
        self.assertEqual(victim_row['status'], 'pending')
        attacker_row = self._assignment_of(attacker['id'])
        self.assertEqual(attacker_row['status'], 'confirmed')
        self.assertNotEqual(attacker_row['id'], victim_row['id'])

    async def test_max_volunteer_repeat_idempotent_empty_and_cross_team_refused(self):
        _, plan1 = assignments._volunteer_db(
            'join', self.sid, 'max', None, None, 'Гость', max_user_id='555',
        )
        self.assertIsNotNone(plan1)
        person_count = len(db.all_people(self.team))
        _, plan2 = assignments._volunteer_db(
            'join', self.sid, 'max', None, 'other_nick', 'Другое Имя', max_user_id='555',
        )
        self.assertIsNotNone(plan2)
        self.assertEqual(plan2.get('already'), True)
        self.assertEqual(db.get_person_by_max_user_id('555')['id'], plan1['person_id'])
        self.assertEqual(len(db.all_people(self.team)), person_count)

        people_before = len(db.all_people(self.team))
        for empty_uid in (None, '', '   '):
            reply, plan = assignments._volunteer_db(
                'join', self.sid, 'max', None, 'max_nick', 'Макс', max_user_id=empty_uid,
            )
            self.assertEqual(reply, 'Не удалось определить аккаунт MAX для отклика.')
            self.assertIsNone(plan)
        self.assertEqual(len(db.all_people(self.team)), people_before)

        other_team = db.create_team('Другая')
        with db.conn() as c:
            c.execute(
                "INSERT INTO people (team_id, name, max_user_id, active, created_at) "
                "VALUES (?, 'Чужой', '777', 1, '2026-01-01T00:00:00')",
                (other_team,),
            )
        reply, plan = assignments._volunteer_db(
            'join', self.sid, 'max', None, None, 'Чужой', max_user_id='777',
        )
        self.assertEqual(reply, 'Этот MAX-аккаунт привязан к другой команде.')
        self.assertIsNone(plan)

    async def test_volunteer_refused_for_unpublished_status_and_foreign_post(self):
        db.put_assignment(self.sid, self.sound, 1, None, 'vacant')
        for status in ('draft', 'reserved', 'polling'):
            db.set_schedule_status(self.sid, status)
            reply, plan = assignments._volunteer_db(
                'join', self.sid, 'tg', self.victim_tg, 'max_nick', 'Макс',
            )
            self.assertEqual(reply, 'Это расписание ещё не опубликовано.')
            self.assertIsNone(plan)
        db.set_schedule_status(self.sid, 'published')

        reply, plan = assignments._volunteer_db(
            'join', self.sid, 'tg', self.victim_tg, 'max_nick', 'Макс',
            chat_id=-100900, message_id=888,
        )
        self.assertEqual(reply, 'Эта кнопка относится не к опубликованному посту расписания.')
        self.assertIsNone(plan)

        reply, plan = assignments._volunteer_db(
            'join', self.sid, 'tg', self.victim_tg, 'max_nick', 'Макс',
            chat_id='-100900', message_id='777',
        )
        self.assertIsNotNone(plan)
        self.assertIn('✅', reply)

    async def test_on_post_volunteer_passes_message_origin(self):
        cb = SimpleNamespace(
            data=f'pub:join:{self.sid}',
            from_user=SimpleNamespace(id=4202, username='vol', first_name='Вол'),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100900), message_id=12345),
            answer=AsyncMock(),
        )
        with patch.object(assignments, '_run_volunteer_plan', new=AsyncMock()) as run_mock:
            await assignments.on_post_volunteer(cb)
            self.assertIsNone(db.get_person_by_tg_id(4202))
            self.assertIn('не к опубликованному посту', cb.answer.await_args.args[0])
            run_mock.assert_awaited_once_with(None)

            cb.message.message_id = 777
            await assignments.on_post_volunteer(cb)
            newcomer = db.get_person_by_tg_id(4202)
            self.assertIsNotNone(self._assignment_of(newcomer['id']))
            self.assertTrue(cb.answer.await_args.args[0].startswith('✅'))

    async def test_prepare_schedule_callback_has_no_network_and_run_plan_executes(self):
        db.put_assignment(self.sid, self.sound, 1, None, 'vacant')
        network_mock = AsyncMock(side_effect=AssertionError('network call inside answer_lock'))
        with (
            patch.object(assignments, 'sync_published_schedule', new=AsyncMock()) as sync_mock,
            patch.object(assignments, 'sync_service_sheet', new=AsyncMock()),
            patch.object(assignments, '_notify_person', new=AsyncMock()) as dm_mock,
            patch.object(assignments, '_notify_team_safe', new=AsyncMock()),
            patch.object(assignments.bot, 'send_message', new=network_mock),
            patch.object(assignments.bot, 'edit_message_text', new=network_mock),
            patch.object(assignments.bot, 'answer_callback_query', new=network_mock, create=True),
        ):
            reply, plan = await assignments.prepare_schedule_callback(
                'join', self.sid, platform='tg', tg_id=4303, username='new_tg', full_name='Новый',
                chat_id=-100900, message_id=777,
            )
            self.assertIn('✅', reply)
            self.assertIsNotNone(plan)
            self.assertEqual(db.get_assignment(plan['aid'])['status'], 'confirmed')
            sync_mock.assert_not_awaited()
            dm_mock.assert_not_awaited()
            network_mock.assert_not_awaited()

            await assignments.run_volunteer_plan(plan)
            dm_mock.assert_awaited_once()
            self.assertTrue(sync_mock.await_count >= 1)
            network_mock.assert_not_awaited()

    async def test_role_title_escaped_in_volunteer_dm_and_cant_pick_body(self):
        evil_title = '<b><a href="https://evil">Звук</a></b>'
        with db.conn() as c:
            c.execute(
                "UPDATE roles SET title = ? WHERE key = ? AND team_id = ?",
                (evil_title, self.sound, self.team),
            )

        dm_mock = AsyncMock(return_value=True)
        with (
            patch.object(assignments, '_notify_person', new=dm_mock),
            patch.object(assignments, 'sync_published_schedule', new=AsyncMock()),
            patch.object(assignments, 'sync_service_sheet', new=AsyncMock()),
            patch.object(assignments, '_notify_team_safe', new=AsyncMock()),
        ):
            plan = {
                'schedule_id': self.sid, 'person_id': self.victim_id, 'aid': 1,
                'human': 'завтра', 'title': evil_title, 'kind_note': '',
                'curator_text': 'text', 'team_id': self.team, 'already': False,
            }
            await assignments._run_volunteer_plan(plan)
        text = dm_mock.await_args.args[1]
        self.assertNotIn('<b>', text)
        self.assertNotIn('<a href=', text)
        self.assertIn('&lt;b&gt;', text)

        aid = db.place_person(
            self.sid, self.sound, 1, self.victim_id, 'pending',
        )['id']
        cb = SimpleNamespace(
            data=f'cans:a:{aid}',
            from_user=SimpleNamespace(id=self.victim_tg),
            message=SimpleNamespace(edit_text=AsyncMock(), message_id=555),
            answer=AsyncMock(),
        )
        with (
            patch.object(assignments, 'sync_published_schedule', new=AsyncMock()),
            patch.object(assignments, 'sync_service_sheet', new=AsyncMock()),
            patch.object(assignments, '_notify_team_safe', new=AsyncMock()),
            patch.object(assignments, 'ask_next_replacement', new=AsyncMock()),
        ):
            await assignments.on_cant_pick(cb)
        edited_text = cb.message.edit_text.await_args.args[0]
        self.assertNotIn('<b>', edited_text)
        self.assertNotIn('<a href=', edited_text)
        self.assertIn('&lt;b&gt;', edited_text)
        cb.answer.assert_awaited()


if __name__ == '__main__':
    unittest.main()
