"""Регрессионные тесты: миграция kind='clean', совмещаемые роли при отказе и отклике."""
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
from fakes import FakeCallback, FakeMessage
from notifications import local_now


class LegacyKindMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.p.start()
        db.init()
        self.team = db.create_team('Команда')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.clean = db.add_role(self.team, '🧹', 'Уборка', 2, key='clean')
        db.toggle_role_combine(self.team, self.clean)
        self.iso = (local_now().date() + timedelta(days=5)).isoformat()
        self.pid = db.add_person(self.team, 'Пётр', 'petr', [(self.sound, 'responsible')])

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_legacy_clean_kind_rows_survive_init_rebuild_and_slots_menu(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.clean, 0, self.pid, 'confirmed', kind='responsible')
        db.create_poll(sid, self.clean, self.pid, kind='clean')
        with db.conn() as c:
            c.execute("UPDATE assignments SET kind = 'clean' WHERE schedule_id = ? AND role = ?", (sid, self.clean))

        db.init()
        db.init()
        row = next(a for a in db.assignments_of(sid) if a['role'] == self.clean)
        self.assertEqual(row['kind'], 'responsible')
        self.assertEqual(row['person_id'], self.pid)
        self.assertEqual(row['status'], 'confirmed')
        self.assertIn('Пётр', scheduler.render(sid, draft=True))
        self.assertTrue(all(p['kind'] == 'responsible' for p in db.polls_of_schedule(sid)))

        markup = kb.slots_menu(self.team, self.iso)
        self.assertTrue(any('cs:' in (b.callback_data or '') for row_k in markup.inline_keyboard for b in row_k))

        row_id = row['id']
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        kept = next(a for a in db.assignments_of(sid) if a['role'] == self.clean and a['status'] == 'confirmed')
        self.assertEqual(kept['id'], row_id)
        self.assertEqual(kept['person_id'], self.pid)

    def test_db_init_and_toggle_do_not_reset_existing_poll_assignment_id(self):
        other = db.add_role(self.team, '📹', 'Камера', 1, key='camera')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, other, 0, self.pid, 'pending')
        row_id = next(a['id'] for a in db.assignments_of(sid) if a['role'] == other)
        candidate = db.add_person(self.team, 'Кандидат', 'cand', [(other, 'responsible')])
        poll_id = db.create_poll(sid, other, candidate, kind='responsible', assignment_id=row_id)

        db.init()
        self.assertEqual(db.get_poll(poll_id)['assignment_id'], row_id)

        self.assertEqual(db.get_poll(poll_id)['assignment_id'], row_id)

    def test_combine_build_does_not_change_main_trainee_rows(self):
        extra = db.add_role(self.team, '🎸', 'Гитара', 1, key='guitar')
        pid2 = db.add_person(self.team, 'Стас', 'stas', [(extra, 'trainee')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, extra, 0, pid2, 'confirmed', kind='trainee')
        db.set_skill(self.pid, extra, 'responsible')
        db.put_assignment(sid, extra, 0, self.pid, 'confirmed', kind='responsible')
        aid_before = next(a['id'] for a in db.assignments_of(sid) if a['kind'] == 'trainee')

        same_sid = scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        row = db.get_assignment(aid_before)
        self.assertEqual(row['kind'], 'trainee')
        self.assertEqual(row['person_id'], pid2)
        self.assertEqual(same_sid, sid)
        self.assertTrue(all(a['kind'] == 'responsible' for a in db.assignments_of(sid) if a['role'] == self.clean))


class CombineDeclineAndVolunteerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.p.start()
        db.init()
        self.team = db.create_team('Команда')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.clean = db.add_role(self.team, '🧺', 'Поддержка', 2, key='support')
        db.toggle_role_combine(self.team, self.clean)
        self.iso = (local_now().date() + timedelta(days=5)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        self.a = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.b = db.add_person(self.team, 'Боря', 'borya', [])
        self.c = db.add_person(self.team, 'Витя', 'vitya', [])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 701 WHERE id = ?', (self.a,))
            c.execute('UPDATE people SET tg_id = 702 WHERE id = ?', (self.b,))
            c.execute('UPDATE people SET tg_id = 703 WHERE id = ?', (self.c,))
        self.sent = []

        async def send(chat_id, text, **kw):
            self.sent.append((chat_id, text, kw))
            return SimpleNamespace(message_id=900 + len(self.sent))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=send),
            patch.object(app.bot, 'edit_message_text', new=AsyncMock()),
            patch('assignments.sending_allowed', return_value=True),
        ]
        for pt in self.patches:
            pt.start()
        for name in ('answer_lock', '_question_lock', '_poll_lock', '_reminder_lock', '_send_poll_lock', '_publish_lock'):
            setattr(assignments, name, asyncio.Lock())

    async def asyncTearDown(self):
        for pt in self.patches:
            pt.stop()
        self.p.stop()
        self.tmp.cleanup()

    async def test_combine_decline_via_cans_and_cant_serve_and_poll_no_no_replacement(self):
        db.put_assignment(self.sid, self.clean, 0, self.a, 'confirmed')
        row_a = next(a['id'] for a in db.assignments_of(self.sid) if a['role'] == self.clean and a['person_id'] == self.a)
        with patch.object(assignments, 'ask_next_replacement', new=AsyncMock()) as repl:
            cb = FakeCallback(701, f'cans:a:{row_a}')
            cb.message = FakeMessage(701, message_id=55)
            await assignments.on_cant_pick(cb)
            repl.assert_awaited()

        db.put_assignment(self.sid, self.clean, 1, self.b, 'confirmed')
        row_b = next(a['id'] for a in db.assignments_of(self.sid) if a['role'] == self.clean and a['person_id'] == self.b)
        msg = FakeMessage(702, text='Не смогу')
        with patch.object(assignments, 'ask_next_replacement', new=AsyncMock()) as repl:
            await assignments._handle_cant_serve(msg)
            repl.assert_awaited()
        self.assertEqual(db.get_assignment(row_b)['status'], 'vacant')

        db.put_assignment(self.sid, self.clean, 2, self.a, 'pending')
        poll_id = db.create_poll(self.sid, self.clean, self.a, kind='responsible')
        poll = db.get_poll(poll_id)
        with patch.object(assignments, 'ask_next_replacement', new=AsyncMock()) as repl:
            cb = FakeCallback(701, f"bq:{poll['id']}:no")
            cb.message = FakeMessage(701, message_id=77)
            await assignments.on_poll_answer(cb)
            repl.assert_awaited()

    async def test_pub_join_respects_combine_capacity_and_never_duplicates_role(self):
        db.set_schedule_status(self.sid, 'published')
        db.put_assignment(self.sid, self.clean, 0, self.a, 'confirmed')
        reply = await assignments.handle_schedule_callback('clean', self.sid, platform='tg', tg_id=703, username='vitya')
        self.assertIn('✅', reply)
        c_rows = [r for r in db.assignments_of(self.sid) if r['person_id'] == self.c]
        self.assertEqual(len(c_rows), 1)
        self.assertEqual(c_rows[0]['status'], 'confirmed')
        self.assertEqual(c_rows[0]['slot'], 1)

        reply2 = await assignments.handle_schedule_callback('clean', self.sid, platform='tg', tg_id=703, username='vitya')
        self.assertIn('уже записан', reply2)
        self.assertEqual(len(db.assignments_of(self.sid)), 2, 'повторный отклик не создаёт третий слот')

        db.place_person(self.sid, self.clean, 1, self.b, 'pending', kind='responsible')
        pending_id = next(a['id'] for a in db.assignments_of(self.sid) if a['person_id'] == self.b)
        spoof = await assignments.handle_schedule_callback(
            'clean', self.sid, platform='max', username='borya', full_name='Боря', max_user_id='max-stranger'
        )
        self.assertNotIn('✅', spoof)
        b_after_spoof = db.get_assignment(pending_id)
        self.assertEqual(b_after_spoof['status'], 'pending', 'чужой MAX user_id с именем Бори не подтверждает слот Бори')
        spoof_person = db.get_person_by_max_user_id('max-stranger')
        if spoof_person is not None:
            self.assertNotEqual(spoof_person['id'], self.b)
            self.assertFalse([r for r in db.assignments_of(self.sid) if r['person_id'] == spoof_person['id']])

        self.assertTrue(db.set_person_max_user_id(self.b, 'max-borya'))
        r3 = await assignments.handle_schedule_callback(
            'clean', self.sid, platform='max', username='other', full_name='Другое Имя', max_user_id='max-borya'
        )
        self.assertIn('✅', r3)
        b_rows = [r for r in db.assignments_of(self.sid) if r['person_id'] == self.b]
        self.assertEqual(len(b_rows), 1)
        self.assertEqual(b_rows[0]['id'], pending_id)
        self.assertEqual(b_rows[0]['status'], 'confirmed')


if __name__ == '__main__':
    unittest.main()
