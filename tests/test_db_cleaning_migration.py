import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('BOT_TOKEN', '123456:TEST_TOKEN')

import db


def _make_old_db(path: str, group_chat_id=None, group_chat_title=None):
    with closing(sqlite3.connect(path)) as c, c:
        c.executescript(f"""
            PRAGMA foreign_keys = ON;
            CREATE TABLE teams (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                group_chat_id INTEGER, group_chat_title TEXT,
                curator_tg_id INTEGER, created_at TEXT NOT NULL);
            INSERT INTO teams (id, name, group_chat_id, group_chat_title, created_at)
                VALUES (1, 'Старая', {group_chat_id if group_chat_id is not None else 'NULL'},
                        {f"'{group_chat_title}'" if group_chat_title is not None else 'NULL'},
                        '2026-01-01');
            CREATE TABLE roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL,
                key TEXT NOT NULL, emoji TEXT NOT NULL, title TEXT NOT NULL,
                slots INTEGER NOT NULL DEFAULT 1, plural TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0, combine INTEGER NOT NULL DEFAULT 0,
                UNIQUE (team_id, key));
            INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order, combine)
                VALUES (1, 'sound', '🎧', 'Звук', 1, 'Звук', 0, 0),
                       (1, 'clean_after', '🧹', 'Уборка после', 2, 'Уборка', 1, 1),
                       (1, 'dishes', '🍽', 'Посуда', 1, 'Посуда', 2, 1);
            CREATE TABLE people (
                id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL,
                name TEXT NOT NULL, username TEXT, tg_id INTEGER UNIQUE,
                active INTEGER NOT NULL DEFAULT 1, keyboard_sent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT);
            INSERT INTO people (id, team_id, name, tg_id) VALUES
                (1, 1, 'Аня', 101), (2, 1, 'Боря', 102), (3, 1, 'Вера', 103);
            CREATE TABLE skills (
                person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE, role TEXT NOT NULL,
                mastery TEXT NOT NULL DEFAULT 'responsible',
                PRIMARY KEY (person_id, role));
            INSERT INTO skills (person_id, role, mastery) VALUES
                (1, 'sound', 'responsible'), (2, 'clean_after', 'responsible'),
                (3, 'clean_after', 'trainee'), (2, 'dishes', 'responsible');
            CREATE TABLE schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL,
                date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
                description TEXT, published_chat_id TEXT, published_message_id INTEGER,
                published_version INTEGER NOT NULL DEFAULT 0, published_snapshot TEXT,
                publish_notice_sent INTEGER NOT NULL DEFAULT 0,
                sheet_chat_id TEXT, sheet_message_id INTEGER,
                UNIQUE (team_id, date));
            INSERT INTO schedules (id, team_id, date, status, description, published_chat_id,
                                   published_message_id, sheet_chat_id, sheet_message_id)
                VALUES (10, 1, '2026-12-01', 'published', 'Описание', '-100555', 777,
                        '-100555', 778),
                       (11, 1, '2026-12-08', 'published', NULL, NULL, NULL, NULL, NULL);
            CREATE TABLE assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, schedule_id INTEGER NOT NULL
                    REFERENCES schedules(id) ON DELETE CASCADE,
                role TEXT NOT NULL, slot INTEGER NOT NULL, person_id INTEGER REFERENCES people(id),
                status TEXT NOT NULL DEFAULT 'pending', asked_at TEXT, reminded_at TEXT,
                remind_count INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT 'responsible', source TEXT NOT NULL DEFAULT 'auto',
                message_id INTEGER, escalated_at TEXT,
                UNIQUE (schedule_id, role, kind, slot));
            INSERT INTO assignments
                (id, schedule_id, role, slot, person_id, status, asked_at, remind_count, kind, message_id)
                VALUES
                (100, 10, 'sound', 0, 1, 'confirmed', '2026-11-28T10:00:00', 0, 'responsible', 50),
                (101, 10, 'clean_after', 0, 2, 'confirmed', '2026-11-28T11:00:00', 2, 'responsible', 51),
                (102, 10, 'clean_after', 1, 3, 'pending', NULL, 0, 'trainee', NULL),
                (103, 10, 'dishes', 0, 1, 'declined', NULL, 0, 'responsible', NULL),
                (104, 11, 'clean_after', 0, 3, 'confirmed', NULL, 0, 'responsible', NULL);
            CREATE TABLE polls (
                id INTEGER PRIMARY KEY AUTOINCREMENT, schedule_id INTEGER NOT NULL
                    REFERENCES schedules(id) ON DELETE CASCADE,
                role TEXT NOT NULL, person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'pending', message_id INTEGER, reminder_message_id INTEGER,
                kind TEXT NOT NULL DEFAULT 'responsible', assignment_id INTEGER,
                created_at TEXT NOT NULL, reminded_at TEXT, remind_count INTEGER NOT NULL DEFAULT 0,
                UNIQUE (schedule_id, role, person_id, kind));
            INSERT INTO polls (id, schedule_id, role, person_id, status, message_id, kind,
                               assignment_id, created_at)
                VALUES (500, 10, 'clean_after', 2, 'yes', 900, 'responsible', 101,
                        '2026-11-28T11:00:00'),
                       (501, 10, 'clean_after', 3, 'pending', 901, 'responsible', 102,
                        '2026-11-28T11:05:00'),
                       (502, 10, 'clean_after', 3, 'closed', 902, 'trainee', NULL,
                        '2026-11-28T11:06:00');
            CREATE TABLE declines (
                schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                role TEXT NOT NULL, PRIMARY KEY (schedule_id, person_id, role));
            INSERT INTO declines (schedule_id, person_id, role)
                VALUES (10, 3, 'clean_after'), (10, 1, 'sound');
            CREATE TABLE settings (
                team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (team_id, key));
        """)


class CleaningMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / 'test.db')
        self.patch = patch.object(db, 'DB_PATH', self.db_path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_single_schedule_schema_and_api(self):
        db.init()
        team = db.create_team('Тест')
        schedule_id = db.create_schedule(team, '2026-12-20')
        self.assertEqual(db.create_schedule(team, '2026-12-20'), schedule_id)
        self.assertEqual(db.get_schedule(team, '2026-12-20')['id'], schedule_id)
        person = db.add_person(team, 'Аня', None, [])
        db.put_assignment(schedule_id, 'sound', 0, person, 'confirmed', kind='responsible')
        self.assertEqual(db.get_assignment(db.assignments_of(schedule_id)[0]['id'])['kind'], 'responsible')
        with db.conn() as c:
            cols = {r['name'] for r in c.execute('PRAGMA table_info(schedules)')}
            self.assertNotIn('kind', cols)
            ddl = c.execute("SELECT sql FROM sqlite_master WHERE name = 'schedules'").fetchone()['sql']
            self.assertIn('UNIQUE (team_id, date)', ddl)
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute('INSERT INTO schedules (team_id, date) VALUES (?, ?)', (team, '2026-12-20'))

    def test_existing_combine_overflow_is_not_deleted(self):
        db.init()
        team = db.create_team('Команда')
        role = db.add_role(team, '🧺', 'Поддержка', 4, key='support')
        db.toggle_role_combine(team, role)
        iso = (date.today() + timedelta(days=7)).isoformat()
        sid = db.create_schedule(team, iso)
        people = [db.add_person(team, f'Человек {i}', None, []) for i in range(4)]
        for slot, person in enumerate(people):
            db.put_assignment(sid, role, slot, person, 'confirmed')
        db.init()
        rows = db.assignments_of(sid)
        self.assertEqual(len(rows), 4)
        self.assertEqual({row['person_id'] for row in rows}, set(people))
        self.assertIsNotNone(db.role_by_key(team, role))

    def test_old_schema_and_combine_roles_survive_with_data(self):
        _make_old_db(self.db_path)
        db.init()
        with db.conn() as c:
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            ddl = c.execute("SELECT sql FROM sqlite_master WHERE name = 'schedules'").fetchone()['sql']
            self.assertIn('UNIQUE (team_id, date)', ddl)
            self.assertNotIn('kind TEXT', ddl)
        main = db.get_schedule_by_id(10)
        self.assertEqual(main['description'], 'Описание')
        self.assertEqual(main['published_message_id'], 777)
        self.assertEqual(main['sheet_message_id'], 778)
        rows = db.assignments_of(10)
        self.assertEqual({r['id'] for r in rows}, {100, 101, 102, 103})
        self.assertEqual(next(r for r in rows if r['id'] == 100)['role'], 'sound')
        self.assertEqual(next(r for r in rows if r['id'] == 101)['role'], 'clean_after')
        self.assertEqual(next(r for r in rows if r['id'] == 102)['kind'], 'trainee')
        self.assertEqual(next(r for r in rows if r['id'] == 103)['role'], 'dishes')
        self.assertEqual(len(db.assignments_of(11)), 1)
        polls = db.polls_of_schedule(10)
        self.assertEqual(len(polls), 3)
        self.assertEqual(next(p for p in polls if p['id'] == 500)['assignment_id'], 101)
        self.assertEqual(next(p for p in polls if p['id'] == 501)['assignment_id'], 102)
        self.assertEqual(db.declined_people(10, 'clean_after'), {3})
        self.assertEqual(db.declined_people(10, 'sound'), {1})
        self.assertIsNotNone(db.role_by_key(1, 'clean_after'))
        self.assertIsNotNone(db.role_by_key(1, 'dishes'))
        self.assertEqual(db.skill_level(2, 'clean_after'), 'responsible')
        self.assertEqual(db.skill_level(2, 'dishes'), 'responsible')
        snapshot_before = self._snapshot_counts()
        db.init()
        self.assertEqual(self._snapshot_counts(), snapshot_before)

    def test_legacy_people_follow_team_cascade(self):
        _make_old_db(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as c, c:
            c.execute('ALTER TABLE people ADD COLUMN max_user_id TEXT')
            c.execute(
                "UPDATE people SET username = 'anya', max_user_id = 'max-1', active = 0, "
                "keyboard_sent = 1, created_at = '2025-12-01' WHERE id = 1"
            )
            c.execute("INSERT INTO teams (id, name, created_at) VALUES (2, 'Удалённая', '2026-01-01')")
            c.execute("INSERT INTO people (id, team_id, name, tg_id) VALUES (4, 2, 'Остаток', 104)")
            c.execute("INSERT INTO skills (person_id, role) VALUES (4, 'sound')")
            c.execute('DELETE FROM teams WHERE id = 2')
        db.init()
        self.assertIsNone(db.get_person(4))
        self.assertEqual(db.skills_of(4), [])
        original = db.get_person(1)
        self.assertEqual(original['username'], 'anya')
        self.assertEqual(original['max_user_id'], 'max-1')
        self.assertEqual(original['active'], 0)
        self.assertEqual(original['keyboard_sent'], 1)
        self.assertEqual(original['created_at'], '2025-12-01')

        team = db.create_team('Удаляемая')
        person = db.add_person(team, 'Временный', None, [('sound', 'responsible')])
        db.delete_team(team)

        self.assertIsNone(db.get_person(person))
        self.assertEqual(db.skills_of(person), [])
        self.assertIsNotNone(db.get_person(1))

    def _make_pr_cleaning_db(self):
        _make_old_db(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as c, c:
            c.execute('PRAGMA foreign_keys = OFF')
            c.execute('PRAGMA legacy_alter_table = ON')
            c.execute('ALTER TABLE schedules RENAME TO schedules_old')
            c.execute('''CREATE TABLE schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT, team_id INTEGER NOT NULL,
                date TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'main', status TEXT NOT NULL DEFAULT 'draft',
                description TEXT, published_chat_id TEXT, published_message_id INTEGER,
                published_version INTEGER NOT NULL DEFAULT 0, published_snapshot TEXT,
                publish_notice_sent INTEGER NOT NULL DEFAULT 0,
                sheet_chat_id TEXT, sheet_message_id INTEGER, UNIQUE (team_id, date, kind))''')
            c.execute('''INSERT INTO schedules SELECT
                id, team_id, date, 'main', status, description, published_chat_id, published_message_id,
                published_version, published_snapshot, publish_notice_sent, sheet_chat_id, sheet_message_id
                FROM schedules_old''')
            c.execute('DROP TABLE schedules_old')
            c.execute("INSERT INTO schedules (id, team_id, date, kind, status) VALUES (20, 1, '2026-12-01', 'cleaning', 'published')")
            c.execute("INSERT INTO schedules (id, team_id, date, kind, status) VALUES (21, 1, '2026-12-08', 'cleaning', 'published')")
            c.execute("UPDATE assignments SET schedule_id = 20, role = 'cleaning', kind = 'responsible', slot = -id WHERE id IN (101, 102, 103)")
            c.execute("UPDATE assignments SET slot = id - 101 WHERE id IN (101, 102, 103)")
            c.execute("UPDATE assignments SET schedule_id = 21, role = 'cleaning', kind = 'responsible' WHERE id = 104")
            c.execute("DELETE FROM polls WHERE id = 502")
            c.execute("UPDATE polls SET schedule_id = 20, role = 'cleaning', kind = 'responsible'")
            c.execute("UPDATE declines SET schedule_id = 20, role = 'cleaning' WHERE role = 'clean_after'")
            c.execute("DELETE FROM roles WHERE key IN ('clean_after', 'dishes')")
            c.execute("DELETE FROM skills WHERE role IN ('clean_after', 'dishes')")

    def test_legacy_cleaning_schedule_merges_into_normal_role(self):
        self._make_pr_cleaning_db()
        db.init()
        self.assertEqual(len(db.recent_schedules(1, 20, '2027-01-01')), 2)
        role = db.role_by_key(1, 'cleaning')
        self.assertTrue(role.combine)
        self.assertGreaterEqual(role.slots, 3)
        rows = db.assignments_of(10)
        self.assertEqual({r['id'] for r in rows}, {100, 101, 102, 103})
        cleaning = [r for r in rows if r['role'] == 'cleaning']
        self.assertEqual(len(cleaning), 3)
        self.assertEqual({r['person_id'] for r in cleaning}, {1, 2, 3})
        self.assertTrue(all(r['kind'] == 'responsible' for r in cleaning))
        self.assertEqual(db.assignments_of(11)[0]['role'], 'cleaning')
        self.assertEqual(len(db.polls_of_schedule(10)), 2)
        self.assertEqual(db.declined_people(10, 'cleaning'), {3})
        snapshot = self._snapshot_counts()
        db.init()
        self.assertEqual(self._snapshot_counts(), snapshot)

    def _snapshot_counts(self):
        with db.conn() as c:
            return tuple(
                c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]
                for t in ('schedules', 'assignments', 'polls', 'declines', 'roles', 'skills')
            )

    def test_service_totals_and_main_history_ignore_combine(self):
        db.init()
        team = db.create_team('Тест')
        sound = db.add_role(team, '🎧', 'Звук', 1, key='sound')
        extra = db.add_role(team, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(team, extra)
        a = db.add_person(team, 'Аня', None, [(sound, 'responsible')])
        b = db.add_person(team, 'Боря', None, [(sound, 'responsible')])
        c = db.add_person(team, 'Вера', None, [])
        before = '2026-12-20'

        def publish(d, entries, status='published'):
            sid = db.create_schedule(team, d)
            for i, (role, pid, st, akind) in enumerate(entries):
                db.put_assignment(sid, role, i, pid, st, kind=akind)
            db.set_schedule_status(sid, status)
            return sid

        publish('2026-12-01', [(sound, a, 'confirmed', 'responsible'), (extra, c, 'confirmed', 'responsible')])
        publish('2026-12-05', [
            (sound, a, 'confirmed', 'responsible'), ('words', a, 'confirmed', 'responsible'),
            ('sound2', None, 'vacant', 'responsible'), (extra, b, 'confirmed', 'responsible'),
        ])
        publish('2026-12-10', [(extra, b, 'confirmed', 'responsible')])
        publish('2026-12-15', [(extra, a, 'confirmed', 'responsible')])
        publish('2026-12-12', [('sound', None, 'vacant', 'responsible')])
        publish('2026-12-14', [(sound, c, 'confirmed', 'responsible')], status='draft')
        publish('2026-12-22', [(sound, a, 'confirmed', 'responsible')])
        totals = db.service_totals(team, before)
        self.assertEqual(totals[a], 2)
        self.assertEqual(totals[b], 0)
        self.assertEqual(totals[c], 0)
        gaps = db.service_gaps(team, before)
        self.assertEqual(gaps[a], 3)
        self.assertEqual(gaps[b], 5)
        self.assertEqual(gaps[c], 5)
        streaks = db.service_streaks(team, before)
        self.assertEqual(streaks.get(a, 0), 0)
        self.assertEqual(db.service_streaks(team, '2026-12-06').get(a), 2)
        stats = db.monthly_stats(team, '2026-12-01', '2026-12-19')
        self.assertEqual(stats['schedules'], 5)
        self.assertEqual(stats['vacant'], 2)
        served_counts = {r['person_id']: r['n'] for r in stats['served']}
        self.assertEqual(served_counts, {a: 2})
        extra_gaps = db.role_gaps(team, extra, before)
        self.assertEqual(extra_gaps[a], 0)
        self.assertEqual(extra_gaps[b], 2)
        self.assertEqual(extra_gaps[c], 4)

    def test_group_chat_is_canonical_for_publish_settings(self):
        db.init()
        team = db.create_team('Тест')
        db.set_setting(team, 'publish_thread_id', '42')
        db.set_setting(team, 'publish_chat', '-100123')
        db.set_setting(team, 'publish_chat_title', 'Общий чат')

        self.assertEqual(db.get_setting(team, 'publish_chat'), '-100123')
        self.assertEqual(db.get_setting(team, 'publish_chat_title'), 'Общий чат')
        t = db.get_team(team)
        self.assertEqual(t['group_chat_id'], -100123)
        self.assertEqual(t['group_chat_title'], 'Общий чат')
        with db.conn() as c:
            keys = {r['key'] for r in c.execute('SELECT key FROM settings WHERE team_id = ?', (team,))}
        self.assertNotIn('publish_chat', keys)
        self.assertNotIn('publish_chat_title', keys)
        self.assertIn('publish_thread_id', keys)
        self.assertEqual(db.get_setting(team, 'publish_thread_id'), '42')

        db.set_team_group(team, -100999, 'Группа')
        self.assertEqual(db.get_setting(team, 'publish_chat'), '-100999')
        self.assertEqual(db.get_setting(team, 'publish_chat_title'), 'Группа')

        db.set_setting(team, 'publish_chat_title', 'Новое название')
        self.assertEqual(db.get_team(team)['group_chat_title'], 'Новое название')
        self.assertEqual(db.get_team(team)['group_chat_id'], -100999)

    def test_init_migrates_legacy_publish_chat_to_group(self):
        path1 = str(Path(self.tmp.name) / 'legacy_only.db')
        _make_old_db(path1)
        with closing(sqlite3.connect(path1)) as c, c:
            c.executemany(
                "INSERT INTO settings (team_id, key, value) VALUES (1, ?, ?)",
                [('publish_chat', '-100777'), ('publish_chat_title', 'Старый чат'), ('publish_thread_id', '9')],
            )
        with patch.object(db, 'DB_PATH', path1):
            db.init()
            self.assertEqual(db.get_setting(1, 'publish_chat'), '-100777')
            self.assertEqual(db.get_setting(1, 'publish_chat_title'), 'Старый чат')
            self.assertEqual(db.get_setting(1, 'publish_thread_id'), '9')
            with db.conn() as c:
                n = c.execute(
                    "SELECT COUNT(*) FROM settings WHERE key IN ('publish_chat', 'publish_chat_title')"
                ).fetchone()[0]
            self.assertEqual(n, 0)
            db.set_setting(1, 'publish_chat', '-100777')

        path2 = str(Path(self.tmp.name) / 'both.db')
        _make_old_db(path2, group_chat_id=-100111, group_chat_title='Групповой')
        with closing(sqlite3.connect(path2)) as c, c:
            c.executemany(
                "INSERT INTO settings (team_id, key, value) VALUES (1, ?, ?)",
                [('publish_chat', '-100222'), ('publish_chat_title', 'Настроечный')],
            )
        with patch.object(db, 'DB_PATH', path2):
            db.init()
            self.assertEqual(db.get_setting(1, 'publish_chat'), '-100111')
            self.assertEqual(db.get_setting(1, 'publish_chat_title'), 'Групповой')
            self.assertEqual(db.get_team(1)['group_chat_id'], -100111)

    def test_partial_indexes_for_pending_reminders_escalations_and_polls(self):
        db.init()
        team = db.create_team('Тест')
        p1 = db.add_person(team, 'Аня', None, [])
        p2 = db.add_person(team, 'Боря', None, [])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = ? WHERE id = ?', (101, p1))
            c.execute('UPDATE people SET tg_id = ? WHERE id = ?', (102, p2))
        sid = db.create_schedule(team, '2026-12-30')
        db.put_assignment(sid, 'sound', 0, p1, 'pending')
        db.put_assignment(sid, 'sound', 1, p2, 'confirmed')
        a1 = db.assignments_of(sid)[0]['id']
        db.mark_asked(a1, '2026-12-20T10:00:00')
        poll_id = db.create_poll(sid, 'sound', p1)
        db.set_poll_message(poll_id, 777)

        with db.conn() as c:
            idx = {
                r['name']: r['sql'] for r in c.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
                ) if r['sql'] and 'WHERE' in r['sql'].upper()
            }
            a_partial = [
                name for name in idx if 'assignments' in name and "status = 'pending'" in idx[name]
            ]
            p_partial = [
                name for name in idx if 'polls' in name and "status = 'pending'" in idx[name]
            ]
            self.assertTrue(a_partial, f'expected partial assignment indexes, got {list(idx)}')
            self.assertTrue(p_partial, f'expected partial poll indexes, got {list(idx)}')
            self.assertTrue(any('escalat' in name for name in a_partial), a_partial)
            self.assertTrue(any('remind' in name for name in a_partial), a_partial)

        self.assertEqual(len(db.pending_reminders('2026-12-21', '2026-12-21T00:00:00', '2026-12-01', 3)), 1)
        self.assertEqual(len(db.pending_escalations('2026-12-21T00:00:00', '2026-12-01')), 1)
        self.assertEqual(len(db.unsent_polls('2026-12-01')), 0)
        self.assertEqual(len(db.pending_poll_reminders('2026-12-21', '2099-01-01T00:00:00', '2026-12-01', 3)), 1)


if __name__ == '__main__':
    unittest.main()
