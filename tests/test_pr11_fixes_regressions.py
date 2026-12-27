import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import assignments
import db
import keyboards as kb
import scheduler
from fakes import FakeCallback, FakeState
from handlers import schedules as schedules_handler
from notifications import local_now

SCHEDULES_LEGACY_DDL = """
CREATE TABLE schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL,
    date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', kind TEXT NOT NULL DEFAULT 'main',
    description TEXT, published_chat_id TEXT, published_message_id INTEGER,
    published_version INTEGER NOT NULL DEFAULT 0, published_snapshot TEXT,
    publish_notice_sent INTEGER NOT NULL DEFAULT 0,
    sheet_chat_id TEXT, sheet_message_id INTEGER,
    UNIQUE (team_id, date, kind))"""


class MigrationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / 'test.db')
        self.path_patch = patch.object(db, 'DB_PATH', self.db_path)
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def _add_kind_column_to_schedules(self, ddl=SCHEDULES_LEGACY_DDL):
        with sqlite3.connect(self.db_path) as c:
            c.execute("PRAGMA foreign_keys = OFF")
            c.execute("PRAGMA legacy_alter_table = ON")
            c.execute("ALTER TABLE schedules RENAME TO schedules_backup")
            c.execute(ddl)
            c.execute("DROP TABLE schedules_backup")

    def test_single_cleaning_migration_survives_kind_and_slot_collisions(self):
        pids = [db.add_person(self.team, f'Чел {i}', None, []) for i in range(3)]
        self._add_kind_column_to_schedules()
        with sqlite3.connect(self.db_path) as c:
            c.execute(
                "INSERT INTO schedules (team_id, date, kind, status) VALUES (?, '2026-12-20', 'cleaning', 'published')",
                (self.team,),
            )
            sid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            rows = [
                ('cleaning', 'responsible', 0, pids[0], 'confirmed'),
                ('cleaning', 'trainee', 0, pids[1], 'pending'),
                ('cleaning', 'clean', 0, pids[2], 'pending'),
            ]
            for role, kind, slot, pid, status in rows:
                c.execute(
                    "INSERT INTO assignments (schedule_id, role, kind, slot, person_id, status) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (sid, role, kind, slot, pid, status),
                )
            for kind, mid in (('trainee', 900), ('clean', 901)):
                c.execute(
                    "INSERT INTO polls (schedule_id, role, person_id, kind, status, message_id, created_at) "
                    "VALUES (?, 'cleaning', ?, ?, 'pending', ?, '2026-01-01')",
                    (sid, pids[1], kind, mid),
                )
            c.execute(
                "INSERT INTO declines (schedule_id, person_id, role) VALUES (?, ?, 'clean')", (sid, pids[2]),
            )
        db.init()
        db.init()
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            scheds = c.execute("SELECT * FROM schedules").fetchall()
            self.assertEqual(len(scheds), 1)
            assigns = c.execute(
                "SELECT role, kind, slot, person_id FROM assignments WHERE schedule_id = ? ORDER BY slot", (scheds[0]['id'],)
            ).fetchall()
            self.assertEqual(len(assigns), 3)
            self.assertTrue(all(a['kind'] == 'responsible' and a['role'] == 'cleaning' for a in assigns))
            self.assertEqual(len({a['slot'] for a in assigns}), 3)
            self.assertEqual({a['person_id'] for a in assigns}, set(pids))
            roles = {a['role'] for a in c.execute("SELECT role FROM declines WHERE schedule_id = ?", (scheds[0]['id'],)).fetchall()}
            self.assertEqual(roles, {'cleaning'})
            self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_merging_cleaning_into_main_keeps_published_sheet_reference(self):
        self._add_kind_column_to_schedules()
        with sqlite3.connect(self.db_path) as c:
            c.execute(
                "INSERT INTO schedules (team_id, date, kind, status) VALUES (?, '2026-12-20', 'main', 'draft')",
                (self.team,),
            )
            c.execute(
                "INSERT INTO schedules (team_id, date, kind, status, sheet_chat_id, sheet_message_id, "
                "published_chat_id, published_message_id) "
                "VALUES (?, '2026-12-20', 'cleaning', 'published', '-1001', 555, '-1001', 777)",
                (self.team,),
            )
        db.init()
        s = db.get_schedule(self.team, '2026-12-20')
        self.assertIsNotNone(s)
        self.assertEqual(s['status'], 'published')
        self.assertEqual(s['sheet_chat_id'], '-1001')
        self.assertEqual(s['sheet_message_id'], 555)
        self.assertEqual(s['published_message_id'], 777)

    def test_rebuild_schedules_dedupes_duplicate_team_dates(self):
        pids = [db.add_person(self.team, f'Чел {i}', None, []) for i in range(2)]
        ddl = SCHEDULES_LEGACY_DDL.replace("UNIQUE (team_id, date, kind)", "UNIQUE (team_id, date, kind, id)")
        self._add_kind_column_to_schedules(ddl)
        with sqlite3.connect(self.db_path) as c:
            c.execute("INSERT INTO schedules (team_id, date, kind, status) VALUES (?, '2026-12-21', 'main', 'draft')", (self.team,))
            c.execute("INSERT INTO schedules (team_id, date, kind, status) VALUES (?, '2026-12-21', 'main', 'published')", (self.team,))
            ids = [r[0] for r in c.execute("SELECT id FROM schedules").fetchall()]
            c.execute(
                "INSERT INTO assignments (schedule_id, role, kind, slot, person_id) VALUES (?, 'sound', 'responsible', 0, ?)",
                (ids[0], pids[0]),
            )
            c.execute(
                "INSERT INTO assignments (schedule_id, role, kind, slot, person_id) VALUES (?, 'sound', 'responsible', 0, ?)",
                (ids[1], pids[1]),
            )
        db.init()
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            scheds = c.execute("SELECT * FROM schedules WHERE team_id = ?", (self.team,)).fetchall()
            self.assertEqual(len(scheds), 1)
            pids_found = {r[0] for r in c.execute("SELECT person_id FROM assignments WHERE schedule_id = ?", (scheds[0]['id'],)).fetchall()}
            self.assertEqual(pids_found, set(pids))
            self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_archived_publish_chat_is_not_reattached_automatically(self):
        other = db.create_team('Вторая')
        with db.conn() as c:
            for tid in (self.team, other):
                c.execute("INSERT INTO settings (team_id, key, value) VALUES (?, 'publish_chat', '-100500')", (tid,))
        db.init()
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -100500)
        self.assertIsNone(db.get_team(other)['group_chat_id'])
        db.set_team_group(self.team, None, None)
        db.init()
        db.init()
        self.assertIsNone(db.get_team(other)['group_chat_id'])
        db.set_team_group(other, -100777, 'Новая')
        with db.conn() as c:
            keys = {r[0] for r in c.execute("SELECT key FROM settings WHERE team_id = ?", (other,)).fetchall()}
        self.assertFalse(keys & {'publish_chat', 'publish_chat_archived', 'migration_group_chat_id'})

    def test_manual_group_choice_clears_duplicate_group_archive(self):
        other = db.create_team('Дубль')
        with db.conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO settings (team_id, key, value) VALUES (?, 'migration_group_chat_id', '-100888')",
                (other,),
            )
            c.execute(
                "INSERT OR REPLACE INTO settings (team_id, key, value) VALUES (?, 'migration_group_chat_title', 'Старая')",
                (other,),
            )
        db.set_team_group(other, -100999, 'Выбранная')
        with db.conn() as c:
            keys = {r[0] for r in c.execute("SELECT key FROM settings WHERE team_id = ?", (other,)).fetchall()}
        self.assertFalse(keys & {'migration_group_chat_id', 'migration_group_chat_title'})


class DraftAndAttendanceRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.iso = (local_now().date() + timedelta(days=10)).isoformat()
        assignments.answer_lock = asyncio.Lock()
        assignments._publish_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def _combine_with_overlimit_confirmed(self):
        rk = db.add_role(self.team, '🧹', 'Уборка', 3, key='clean_extra')
        db.toggle_role_combine(self.team, rk)
        p1 = db.add_person(self.team, 'Первый', None, [])
        db.add_person(self.team, 'Второй', None, [])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, rk, 2, p1, status='confirmed', source='curator')
        db.update_role(self.team, rk, slots=1)
        db.prune_responsible_slots(sid, db.roles_for_team(self.team))
        return rk

    async def test_combine_slot_limit_holds_in_build_draft_and_auto_assign(self):
        rk = self._combine_with_overlimit_confirmed()
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        people = [a for a in db.assignments_of(db.get_schedule(self.team, self.iso)['id'])
                  if a['role'] == rk and a['person_id'] is not None]
        self.assertEqual(len(people), 1)
        sid = db.get_schedule(self.team, self.iso)['id']
        scheduler.auto_assign_responsible(sid)
        people = [a for a in db.assignments_of(sid) if a['role'] == rk and a['person_id'] is not None]
        self.assertEqual(len(people), 1)

    def _started_attendance_setup(self):
        rk = db.add_role(self.team, '🎧', 'Звук', 2, key='sound')
        ck = db.add_role(self.team, '🧹', 'Уборка', 2, key='clean_up')
        db.toggle_role_combine(self.team, ck)
        p1 = db.add_person(self.team, 'Пётр', None, [(rk, 'responsible')])
        p2 = db.add_person(self.team, 'Аня', None, [(rk, 'responsible')])
        p3 = db.add_person(self.team, 'Борис', None, [(rk, 'responsible')])
        db.set_team_curator(self.team, 900)
        db.set_main_service_day(self.team, local_now().weekday())
        db.set_setting(self.team, 'service_start_time', '00:00')
        iso = local_now().date().isoformat()
        sid = db.create_schedule(self.team, iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, rk, 0, p1, 'pending')
        db.put_assignment(sid, rk, 1, p2, 'confirmed')
        db.put_assignment(sid, ck, 0, p3, 'pending')
        rows = db.assignments_of(sid)
        aid_main = next(a['id'] for a in rows if a['role'] == rk and a['person_id'] == p1)
        aid_conf = next(a['id'] for a in rows if a['role'] == rk and a['person_id'] == p2)
        aid_comb = next(a['id'] for a in rows if a['role'] == ck)
        return sid, rk, ck, p1, p2, p3, aid_main, aid_conf, aid_comb

    async def test_not_served_survives_replacement_and_can_be_cleared(self):
        sid, rk, ck, p1, p2, p3, aid_main, aid_conf, aid_comb = self._started_attendance_setup()
        iso = local_now().date().isoformat()
        p4 = db.add_person(self.team, 'Галина', None, [(rk, 'responsible')])
        with patch.object(assignments, 'safe_edit', new=AsyncMock()), \
                patch.object(assignments, 'sync_published_schedule', new=AsyncMock()):
            await assignments.on_attendance_mark(FakeCallback(900, f'atm:{aid_main}:no'))
            stats = db.monthly_stats(self.team, iso, iso)
            self.assertIn(p1, {r['person_id'] for r in stats['not_served']})

            await assignments.on_attendance_person(FakeCallback(900, f'atp:{aid_main}:{p4}'))
            stats = db.monthly_stats(self.team, iso, iso)
            self.assertIn(p1, {r['person_id'] for r in stats['not_served']})
            self.assertIn(p4, {r['person_id'] for r in stats['served']})

            await assignments.on_attendance_mark(FakeCallback(900, f'atm:{aid_conf}:no'))
            stats = db.monthly_stats(self.team, iso, iso)
            self.assertIn(p2, {r['person_id'] for r in stats['not_served']})
            await assignments.on_attendance_mark(FakeCallback(900, f'atm:{aid_conf}:yes'))
            stats = db.monthly_stats(self.team, iso, iso)
            self.assertNotIn(p2, {r['person_id'] for r in stats['not_served']})

    async def test_attendance_mark_on_vacant_row_does_not_crash(self):
        sid, rk, ck, p1, p2, p3, aid_main, aid_conf, aid_comb = self._started_attendance_setup()
        db.put_assignment(sid, rk, 5, None, 'vacant')
        row = next(a for a in db.assignments_of(sid) if a['slot'] == 5 and a['role'] == rk)
        cb = FakeCallback(900, f'atm:{row["id"]}:yes')
        with patch.object(assignments, 'safe_edit', new=AsyncMock()), \
                patch.object(assignments, 'sync_published_schedule', new=AsyncMock()):
            await assignments.on_attendance_mark(cb)
        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertTrue(cb.answers)

    async def test_combine_attendance_replacement_allows_person_from_main_role(self):
        sid, rk, ck, p1, p2, p3, aid_main, aid_conf, aid_comb = self._started_attendance_setup()
        cb = FakeCallback(900, f'atp:{aid_comb}:{p2}')
        with patch.object(assignments, 'safe_edit', new=AsyncMock()), \
                patch.object(assignments, 'sync_published_schedule', new=AsyncMock()):
            await assignments.on_attendance_person(cb)
        self.assertEqual(db.get_assignment(aid_comb)['person_id'], p2)
        self.assertEqual(db.get_assignment(aid_comb)['status'], 'confirmed')


class UiAndBookingRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.iso = (local_now().date() + timedelta(days=30)).isoformat()
        self.role = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.pid = db.add_person(self.team, 'Иван', None, [(self.role, 'responsible')])
        db.set_team_curator(self.team, 900)
        assignments.answer_lock = asyncio.Lock()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_editing_reserved_booking_does_not_send_questions(self):
        sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(sid, 'reserved')
        cb = FakeCallback(900, f'cp:{self.iso}:{self.role}:r:0:{self.pid}:{self.team}')
        state = FakeState({'team_id': self.team})
        with patch('handlers.schedules.ask_person', new=AsyncMock()) as ask, \
                patch('handlers.schedules.close_person_poll', new=AsyncMock()), \
                patch('handlers.schedules.close_role_polls_if_staffed', new=AsyncMock()), \
                patch('handlers.schedules.sync_published_schedule', new=AsyncMock()), \
                patch('handlers.schedules.sync_service_sheet', new=AsyncMock()), \
                patch('handlers.schedules.show_card', new=AsyncMock()):
            await schedules_handler.apply_change_person(cb, state)
        ask.assert_not_awaited()
        rows = db.assignments_of(sid)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]['asked_at'])
        self.assertTrue(rows[0]['reserved'])

    async def test_slots_menu_ignores_trainee_slots_for_responsible_buttons(self):
        sid = db.create_schedule(self.team, self.iso)
        t1 = db.add_person(self.team, 'Стажёр 1', None, [(self.role, 'trainee')])
        t2 = db.add_person(self.team, 'Стажёр 2', None, [])
        db.put_assignment(sid, self.role, 0, t1, 'pending', kind='trainee')
        db.put_assignment(sid, self.role, 1, t2, 'pending', kind='trainee')
        markup = kb.slots_menu(self.team, self.iso)
        datas = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
        self.assertFalse(any(d.startswith(f'cs:{self.iso}:{self.role}:r:1:') for d in datas), datas)

    async def test_attendance_card_hides_roles_without_assignments(self):
        rk2 = db.add_role(self.team, '📹', 'Видео', 1, key='video')
        sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, self.role, 0, self.pid, 'confirmed')
        with patch('keyboards.scheduler.service_started', return_value=True):
            markup = kb.schedule_card(self.team, self.iso)
        datas = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
        self.assertIn(f'atb:{sid}:{self.role}', datas)
        self.assertNotIn(f'atb:{sid}:{rk2}', datas)

    async def test_combine_role_rejects_trainee_slot_callbacks(self):
        ck = db.add_role(self.team, '🧹', 'Уборка', 1, key='clean_extra')
        db.toggle_role_combine(self.team, ck)
        sid = db.create_schedule(self.team, self.iso)
        state = FakeState({'team_id': self.team})
        cb1 = FakeCallback(900, f'cs:{self.iso}:{ck}:t:0:{self.team}')
        await schedules_handler.cb_change_slot(cb1, state)
        self.assertTrue(cb1.answers[-1][1])
        cb2 = FakeCallback(900, f'cp:{self.iso}:{ck}:t:0:{self.pid}:{self.team}')
        with patch('handlers.schedules.show_card', new=AsyncMock()):
            await schedules_handler.apply_change_person(cb2, state)
        self.assertFalse([a for a in db.assignments_of(sid) if a['kind'] == 'trainee'])


class FollowUpReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.iso = (local_now().date() + timedelta(days=5)).isoformat()

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_pub_join_confirmed_on_combine_can_join_main_role(self):
        main_rk = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        comb_rk = db.add_role(self.team, '🧹', 'Уборка', 1, key='clean_extra')
        db.toggle_role_combine(self.team, comb_rk)
        pid = db.add_person(self.team, 'Служитель', None, [(main_rk, 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(sid, 'published')
        db.put_assignment(sid, comb_rk, 0, pid, 'confirmed')
        db.put_assignment(sid, main_rk, 0, None, 'vacant')
        sched = db.get_schedule_by_id(sid)
        text, plan = assignments._media_join_db(sched, db.get_person(pid), scheduler.human_date(self.iso))
        self.assertFalse(plan.get('already'), text)
        main_rows = [a for a in db.assignments_of(sid) if a['role'] == main_rk and a['person_id'] == pid]
        self.assertEqual(len(main_rows), 1)
        self.assertEqual(main_rows[0]['status'], 'confirmed')
        self.assertEqual(db.get_assignment(main_rows[0]['id'])['role'], main_rk)

    async def test_card_text_stays_within_telegram_limit(self):
        for i in range(6):
            rk = db.add_role(self.team, '🎧', f'Очень длинное название роли номер {i}', 20, key=f'role{i}')
            for j in range(20):
                pid = db.add_person(self.team, f'Фамилия Имя Отчество Человек {i}-{j} Длинный', None, [(rk, 'responsible')])
                sid = db.create_schedule(self.team, self.iso)
                db.put_assignment(sid, rk, j, pid, 'pending')
        sid = db.get_schedule(self.team, self.iso)['id']
        with db.conn() as c:
            c.execute("UPDATE schedules SET description = ? WHERE id = ?", ('описание & <b> ' * 150, sid))
        text = schedules_handler.card_text(self.team, self.iso)
        self.assertLess(len(text), 4096)
        self.assertIn('Подтвердили:', text)
        self.assertTrue(text.startswith('<b>') and '</b>' in text[:200])
