import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import assignments
import auto
import db
import scheduler
from fakes import FakeCallback, FakeState
from handlers import schedules as schedules_handler
from notifications import local_now


class ReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.iso = (local_now().date() + timedelta(days=3)).isoformat()
        assignments._publish_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_autopilot_skips_empty_team_and_rebuilds_after_role_change(self):
        db.set_main_service_day(self.team, date.fromisoformat(self.iso).weekday())
        db.set_setting(self.team, 'lead_days', 10)
        with patch('auto.scheduler.nearest_service_date', return_value=self.iso), \
                patch('auto.publish_schedule', new=AsyncMock(return_value=True)) as publish:
            self.assertEqual(await auto.create_due_schedules(self.team), [])
            publish.assert_not_awaited()

        role = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        person = db.add_person(self.team, 'Аня', None, [(role, 'responsible')])
        with patch('auto.scheduler.nearest_service_date', return_value=self.iso), \
                patch('auto.ask_everyone', new=AsyncMock(return_value=0)), \
                patch('auto.publish_schedule', new=AsyncMock(return_value=True)):
            await auto.create_due_schedules(self.team)
        sid = db.get_schedule(self.team, self.iso)['id']
        db.set_schedule_status(sid, 'published')
        extra = db.add_role(self.team, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(self.team, extra)
        with patch('auto.scheduler.nearest_service_date', return_value=self.iso), \
                patch('auto.ask_everyone', new=AsyncMock(return_value=0)), \
                patch('auto.sync_published_schedule', new=AsyncMock(return_value=True)):
            await auto.create_due_schedules(self.team)
        rows = db.assignments_of(sid)
        self.assertEqual({row['role'] for row in rows}, {role, extra})
        self.assertIn(person, {row['person_id'] for row in rows})
        self.assertTrue(all(row['status'] == 'pending' for row in rows))

    async def test_unconfigured_start_time_locks_today_and_selects_next_date(self):
        self.assertTrue(db.service_started(self.team, local_now().date().isoformat()))
        db.set_main_service_day(self.team, local_now().weekday())
        expected = (local_now().date() + timedelta(days=7)).isoformat()
        self.assertEqual(scheduler.nearest_service_date(self.team), expected)
        with self.assertRaises(ValueError):
            scheduler.build_draft(self.team, local_now().date().isoformat())

    async def test_publication_without_destination_returns_false_without_published_status(self):
        role = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, role, 0, None, 'vacant')
        with patch('assignments.ask_everyone', new=AsyncMock(return_value=0)), \
                patch('assignments._notify_team_safe', new=AsyncMock()) as notify:
            self.assertFalse(await assignments.publish_schedule(sid))
            self.assertFalse(await assignments.publish_schedule(sid))
        self.assertNotEqual(db.get_schedule_by_id(sid)['status'], 'published')
        notify.assert_awaited_once()

    async def test_initial_post_error_is_notified_once_per_reason(self):
        role = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, role, 0, None, 'vacant')
        db.set_setting(self.team, 'publish_chat', '-1001')
        sched = db.get_schedule_by_id(sid)
        with patch.object(app.bot, 'send_message', new=AsyncMock(side_effect=RuntimeError('chat unavailable'))), \
                patch('assignments._notify_team_safe', new=AsyncMock()) as notify:
            self.assertIsNone(await assignments._send_initial_tg_post(sched, '-1001', 'text'))
            self.assertIsNone(await assignments._send_initial_tg_post(sched, '-1001', 'text'))
        await asyncio.sleep(0)
        notify.assert_awaited_once()

    async def test_existing_sheet_has_visible_result(self):
        sid = db.create_schedule(self.team, self.iso)
        db.save_sheet_message(sid, '900', 77)
        cb = FakeCallback(900, f'sh:{self.iso}:{self.team}')
        with patch('handlers.schedules.sync_service_sheet', new=AsyncMock(return_value=True)):
            await schedules_handler.open_sheet(cb, self.team, self.iso)
        self.assertEqual(cb.answers[-1][0], 'Лист обновлён')
        self.assertEqual(cb.message.answers, [])

    async def test_night_attendance_removes_post_buttons_and_does_not_retry_gone_dm(self):
        role = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        person = db.add_person(self.team, 'Аня', None, [(role, 'responsible')])
        today = local_now().date().isoformat()
        db.set_main_service_day(self.team, local_now().weekday())
        sid = db.create_schedule(self.team, today)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, role, 0, person, 'pending')
        row = db.assignments_of(sid)[0]
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = 501 WHERE id = ?', (person,))
        db.mark_asked(row['id'], '2027-01-01T10:00:00', 55)
        db.add_published_post(sid, 'tg', '-1001', 88)
        with patch('assignments.sending_allowed', return_value=False), \
                patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()) as edit_post, \
                patch('assignments._safe_edit_dm', new=AsyncMock(return_value=False)) as edit_dm:
            await assignments.review_attendance(sid)
            await assignments.review_attendance(sid)
        edit_post.assert_awaited_once()
        edit_dm.assert_awaited_once()
        post_key = f'attendance_post_buttons_removed:{sid}:tg:88'
        dm_key = f'attendance_dm_cleared:{row["id"]}'
        old_attempt = (local_now() - timedelta(hours=7)).isoformat(timespec='seconds')
        db.set_app_setting(post_key, old_attempt)
        db.set_app_setting(dm_key, old_attempt)
        with patch('assignments.sending_allowed', return_value=False), \
                patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()) as retry_post, \
                patch('assignments._safe_edit_dm', new=AsyncMock(return_value=False)) as retry_dm:
            await assignments.review_attendance(sid)
        retry_post.assert_awaited_once()
        retry_dm.assert_awaited_once()

    async def test_conflicting_chat_migration_preserves_legacy_settings(self):
        other = db.create_team('Другая')
        with db.conn() as c:
            for team_id in (self.team, other):
                c.execute("INSERT INTO settings (team_id, key, value) VALUES (?, 'publish_chat', '-1001')", (team_id,))
        db.init()
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -1001)
        self.assertIsNone(db.get_team(other)['group_chat_id'])
        with db.conn() as c:
            preserved = c.execute(
                "SELECT value FROM settings WHERE team_id = ? AND key = 'publish_chat'", (other,)
            ).fetchone()
        self.assertEqual(preserved['value'], '-1001')
        self.assertFalse(db.get_setting(other, 'publish_chat'))
        db.init()

        username_team = db.create_team('Канал')
        with db.conn() as c:
            c.execute("INSERT INTO settings (team_id, key, value) VALUES (?, 'publish_chat', '@channel')", (username_team,))
        db.init()
        self.assertIsNone(db.get_team(username_team)['group_chat_id'])
        with db.conn() as c:
            preserved_username = c.execute(
                "SELECT value FROM settings WHERE team_id = ? AND key = 'publish_chat'", (username_team,)
            ).fetchone()
        self.assertEqual(preserved_username['value'], '@channel')

        different = db.create_team('Разные чаты')
        db.set_team_group(different, -1002, 'Группа')
        with db.conn() as c:
            c.execute("INSERT INTO settings (team_id, key, value) VALUES (?, 'publish_chat', '-1003')", (different,))
        db.init()
        self.assertEqual(db.get_team(different)['group_chat_id'], -1002)
        with db.conn() as c:
            preserved = c.execute(
                "SELECT value FROM settings WHERE team_id = ? AND key = 'publish_chat'", (different,)
            ).fetchone()
        self.assertEqual(preserved['value'], '-1003')
        self.assertEqual(db.get_setting(different, 'publish_chat'), '-1002')
        db.set_team_group(different, -1004, 'Новая группа')
        self.assertEqual(db.get_setting(different, 'publish_chat'), '-1004')
        with db.conn() as c:
            self.assertIsNone(c.execute(
                "SELECT value FROM settings WHERE team_id = ? AND key = 'publish_chat'", (different,)
            ).fetchone())

    async def test_manual_replacement_preserves_combine_roles(self):
        db.set_team_curator(self.team, 900)
        sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        support = db.add_role(self.team, '🧺', 'Поддержка', 2, key='support')
        db.toggle_role_combine(self.team, support)
        person = db.add_person(self.team, 'Аня', None, [])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, support, 0, person, 'pending')
        cb = FakeCallback(900, f'cp:{self.iso}:{sound}:r:0:{person}:{self.team}')
        with patch('handlers.schedules.ask_person', new=AsyncMock()), \
                patch('handlers.schedules.sync_published_schedule', new=AsyncMock()), \
                patch('handlers.schedules.sync_service_sheet', new=AsyncMock()):
            await schedules_handler.apply_change_person(cb, FakeState({'team_id': self.team}))
        rows = db.assignments_of(sid)
        self.assertEqual(next(a for a in rows if a['role'] == support)['status'], 'pending')
        self.assertEqual(next(a for a in rows if a['role'] == sound)['person_id'], person)

        other = db.add_person(self.team, 'Борис', None, [])
        db.put_assignment(sid, sound, 0, other, 'pending')
        cb = FakeCallback(900, f'cp:{self.iso}:{support}:r:1:{other}:{self.team}')
        with patch('handlers.schedules.ask_person', new=AsyncMock()), \
                patch('handlers.schedules.sync_published_schedule', new=AsyncMock()), \
                patch('handlers.schedules.sync_service_sheet', new=AsyncMock()):
            await schedules_handler.apply_change_person(cb, FakeState({'team_id': self.team}))
        rows = db.assignments_of(sid)
        normal = next(a for a in rows if a['role'] == sound and a['person_id'] == other)
        self.assertEqual(normal['status'], 'pending')
        self.assertEqual(next(a for a in rows if a['role'] == support and a['slot'] == 1)['status'], 'pending')

    async def test_removing_today_time_cannot_start_event_early(self):
        today = local_now().date()
        db.set_setting(self.team, 'service_start_time', '{\"' + str(today.weekday()) + '\": \"23:59\"}')
        with patch('db.local_now', return_value=local_now().replace(hour=12, minute=0)):
            with self.assertRaises(ValueError):
                db.set_service_start(self.team, today.weekday(), None)
            self.assertFalse(db.service_started(self.team, today.isoformat()))


if __name__ == '__main__':
    unittest.main()
