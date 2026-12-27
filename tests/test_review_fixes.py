"""Регрессионные тесты на 7 находок независимого ревью."""
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import assignments
import db
import mirror
import scheduler
from handlers import teams as teams_handler
from handlers import schedules as schedules_handler
from notifications import local_now
from fakes import FakeCallback, FakeMessage, FakeState


class MirrorCleanupUptimeTests(unittest.TestCase):
    def test_mirror_cleanup_runs_after_boot_uptime_less_than_day(self):
        # На свежей машине/контейнере аптайм мал — очистка обязана сработать, а не ждать сутки аптайма
        with patch.object(db, 'mirror_cleanup') as cleanup, patch('mirror.time.time', return_value=1000.0):
            mirror._last_cleanup = 0.0
            mirror._maybe_cleanup()
            mirror._maybe_cleanup()
        cleanup.assert_called_once_with(90)
        mirror._last_cleanup = time.time()


class ReviewDbAndLogicTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.p1 = db.add_person_by_tg_id(self.team, 101)
        db.rename(self.p1, 'Аня')
        db.set_skill(self.p1, self.sound, 'responsible')
        self.p2 = db.add_person_by_tg_id(self.team, 102)
        db.rename(self.p2, 'Боря')
        db.set_skill(self.p2, self.sound, 'responsible')
        self.iso = (local_now().date() + timedelta(days=3)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(self.sid, 'published')
        db.set_setting(self.team, 'publish_chat', '-1001')
        self.sent = []
        self.edits = []

        async def send(chat_id, text, **kw):
            self.sent.append((chat_id, text, kw))
            return SimpleNamespace(message_id=800 + len(self.sent))

        async def edit(text, chat_id, message_id, **kw):
            self.edits.append((chat_id, message_id, text, kw))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=send),
            patch.object(app.bot, 'edit_message_text', side_effect=edit),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()),
            patch.object(assignments, 'sending_allowed', return_value=True),
        ]
        for p in self.patches:
            p.start()
        for name in ('answer_lock', '_question_lock', '_poll_lock', '_reminder_lock', '_send_poll_lock', '_publish_lock'):
            setattr(assignments, name, asyncio.Lock())

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_text_yes_confirms_open_poll_not_falsely_says_no_questions(self):
        db.put_assignment(self.sid, self.sound, 0, None, 'vacant')
        poll_id = db.create_poll(self.sid, self.sound, self.p2, kind='responsible', assignment_id=db.assignments_of(self.sid)[0]['id'])
        poll = db.get_poll(poll_id)
        db.set_poll_message(poll_id, 333)

        msg = SimpleNamespace(
            from_user=SimpleNamespace(id=102, username=None, first_name='Боря'),
            text='+',
            answer=AsyncMock(return_value=SimpleNamespace(message_id=99)),
        )
        handled = await assignments.try_text_confirmation(msg)

        self.assertTrue(handled)
        self.assertEqual(db.get_poll(poll_id)['status'], 'yes')
        rows = [r for r in db.assignments_of(self.sid) if r['person_id'] == self.p2 and r['status'] == 'confirmed']
        self.assertTrue(rows, 'открытый опрос должен закрепиться за нажавшим через текстовое «+»')
        self.assertFalse(any('нет вопросов' in (a.args[0] if a.args else '') for a in msg.answer.await_args_list))
        _ = poll

    async def test_cancel_buttons_in_team_forms_clear_fsm_state(self):
        db.set_team_curator(self.team, 900)
        # Формы RoleForm, RoleCuratorForm, ServiceTimeForm отменяются через свои кнопки «Отмена»
        cancel_datas = [
            f'tm:{self.team}:roles',
            f'tm:{self.team}:rcur_role:{self.sound}',
            f'tm:{self.team}:service_time',
            f'tm:{self.team}:rcur',
        ]
        for data in cancel_datas:
            state = FakeState({'team_id': self.team}, state=SimpleNamespace(name='fake_form'))
            cb = FakeCallback(900, data)
            await teams_handler.cb_team(cb, state)
            self.assertIsNone(state.state, f'{data} не сбросил FSM state')
            self.assertEqual(state.data.get('team_id'), self.team)

    async def test_publish_without_chat_updates_card_without_extra_messages(self):
        db.set_team_curator(self.team, 900)
        db.set_team_group(self.team, None, None)
        db.put_assignment(self.sid, self.sound, 0, self.p1, 'confirmed')
        cb = FakeCallback(900, f'pb:{self.iso}:{self.team}')
        cb.message = FakeMessage(900, message_id=77)
        state = FakeState({'team_id': self.team})
        await schedules_handler.cb_publish(cb, state)

        self.assertTrue(cb.message.edit_text.await_count >= 1)
        self.assertEqual(cb.message.answers, [])
        self.assertEqual(len(cb.answers), 1)

    async def test_curator_combine_candidates_menu_uses_role_gap_order(self):
            clean_key = db.add_role(self.team, '🧹', 'Уборка', 2, key='clean')
            db.toggle_role_combine(self.team, clean_key)
            past_iso = (local_now().date() - timedelta(days=4)).isoformat()
            past_sid = db.create_schedule(self.team, past_iso)
            db.put_assignment(past_sid, clean_key, 0, self.p1, 'confirmed', kind='responsible')
            db.set_schedule_status(past_sid, 'published')

            # p1 служит сегодня на основной роли И недавно стоял в уборке; p2 свободен и стоял давно
            db.put_assignment(self.sid, self.sound, 0, self.p1, 'confirmed')
            cand = scheduler.manual_candidates(self.team, clean_key, 'responsible', self.iso, self.sid, slot=0)
            ids = [p['id'] for p, _tag in cand]
            self.assertEqual(ids[:2], [self.p2, self.p1], ids)

            db.place_person(self.sid, clean_key, 0, None, 'vacant', kind='responsible')
            cb = FakeCallback(900, f'cs:{self.iso}:{clean_key}:r:0:{self.team}')
            cb.message = FakeMessage(900, message_id=78)
            state = FakeState({'team_id': self.team})
            db.set_team_curator(self.team, 900)
            await schedules_handler.cb_change_slot(cb, state)
            markup = cb.message.edit_text.await_args.kwargs.get('reply_markup') or cb.message.edit_text.await_args.args[1]
            btn_texts = [b.text for row in markup.inline_keyboard for b in row]
            p1_idx = next(i for i, t in enumerate(btn_texts) if 'Аня' in t)
            p2_idx = next(i for i, t in enumerate(btn_texts) if 'Боря' in t)
            self.assertLess(p2_idx, p1_idx)



class RecoverInterruptedRebuildTests(unittest.TestCase):
    def test_recover_legacy_schedules_old_and_settings_old_without_team_id(self):
        tmp = tempfile.mktemp(suffix='.db')
        try:
            with closing(sqlite3.connect(tmp)) as c, c:
                c.executescript('''
                    CREATE TABLE teams (id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT);
                    INSERT INTO teams (id, name, created_at) VALUES (1, 'Старая', '2026-01-01');
                    CREATE TABLE schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL, date TEXT NOT NULL, status TEXT NOT NULL, UNIQUE(team_id, date));
                    CREATE TABLE schedules_old (id INTEGER PRIMARY KEY, date TEXT NOT NULL, status TEXT NOT NULL);
                    INSERT INTO schedules_old (id, date, status) VALUES (10, '2026-09-01', 'published');
                    CREATE TABLE settings (team_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(team_id, key));
                    CREATE TABLE settings_old (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO settings_old (key, value) VALUES ('publish_chat', '-100777');
                ''')
            with patch.object(db, 'DB_PATH', tmp):
                db._recover_interrupted_rebuilds()
                with closing(sqlite3.connect(tmp)) as c, c:
                    sch = c.execute("SELECT id, team_id, date, status FROM schedules").fetchall()
                    st = c.execute("SELECT team_id, key, value FROM settings").fetchall()
                    old_left = c.execute("SELECT name FROM sqlite_master WHERE name LIKE '%_old'").fetchall()
                self.assertEqual(sch, [(10, 1, '2026-09-01', 'published')])
                self.assertEqual(st, [(1, 'publish_chat', '-100777')])
                self.assertEqual(old_left, [])
        finally:
            for ext in ('', '-wal', '-shm'):
                if os.path.exists(tmp + ext):
                    os.unlink(tmp + ext)


if __name__ == '__main__':
    unittest.main()
