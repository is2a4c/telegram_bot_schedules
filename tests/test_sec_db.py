import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('BOT_TOKEN', '123456:TEST_TOKEN')

import db


class SecDbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_file = str(Path(self.tmp.name) / 'test.db')
        self.path_patch = patch.object(db, 'DB_PATH', self.db_file)
        self.path_patch.start()
        db.init()
        self.team1 = db.create_team('Команда 1')
        self.team2 = db.create_team('Команда 2')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()


class MaxUserIdMigrationTests(SecDbTestCase):
    def test_migration_adds_max_user_id_idempotently_and_unique_index(self):
        pid = db.add_person(self.team1, 'Аня', 'anya', [])
        with db.conn() as c:
            c.execute("DROP INDEX idx_people_max_user_id")
            c.execute("ALTER TABLE people DROP COLUMN max_user_id")
        self.assertNotIn('max_user_id', [r['name'] for r in self._people_columns()])

        db.init()
        cols = [r['name'] for r in self._people_columns()]
        self.assertIn('max_user_id', cols)
        person = db.get_person(pid)
        self.assertEqual(person['name'], 'Аня')
        self.assertIsNone(person['max_user_id'])

        db.upsert_passive_max_person('max-1', 'Макс', team_id=self.team1)
        db.upsert_passive_max_person('max-2', 'Макс 2', team_id=self.team1)
        db.init()

        cols = [r['name'] for r in self._people_columns()]
        self.assertEqual(cols.count('max_user_id'), 1)
        self.assertEqual(db.get_person_by_max_user_id('max-1')['name'], 'Макс')
        with self.assertRaises(sqlite3.IntegrityError):
            with db.conn() as c:
                c.execute(
                    "INSERT INTO people (team_id, name, max_user_id) VALUES (?, ?, ?)",
                    (self.team1, 'Дубль', 'max-1'),
                )

    def test_schema_has_max_user_id_and_multiple_nulls_allowed(self):
        db.add_person(self.team1, 'Без MAX 1', None, [])
        db.add_person(self.team1, 'Без MAX 2', None, [])
        with db.conn() as c:
            count = c.execute(
                "SELECT COUNT(*) FROM people WHERE max_user_id IS NULL"
            ).fetchone()[0]
        self.assertEqual(count, 2)

    def _people_columns(self):
        with db.conn() as c:
            return c.execute("PRAGMA table_info(people)").fetchall()


class MaxPersonTests(SecDbTestCase):
    def test_never_matches_by_name_or_username_and_leaves_tg_fields_null(self):
        existing = db.add_person(self.team1, 'Аня', 'maxhandle', [('sound', 'responsible')])
        db.add_person(self.team2, 'Другая Аня', None, [])

        created = db.upsert_passive_max_person('maxhandle', 'Аня', team_id=self.team1)
        self.assertIsNotNone(created)
        self.assertNotEqual(created['id'], existing)
        self.assertEqual(created['max_user_id'], 'maxhandle')
        self.assertIsNone(created['username'])
        self.assertIsNone(created['tg_id'])
        self.assertEqual(created['active'], 1)
        self.assertEqual(created['team_id'], self.team1)
        self.assertIsNotNone(created['created_at'])
        self.assertIsNone(db.get_person(existing)['max_user_id'])

    def test_repeat_call_returns_same_row_and_updates_only_placeholder_name(self):
        first = db.upsert_passive_max_person('m-100', None, team_id=self.team1)
        self.assertEqual(first['name'], 'max m-100')

        renamed = db.upsert_passive_max_person('m-100', 'Реальное Имя', team_id=self.team1)
        self.assertEqual(renamed['id'], first['id'])
        self.assertEqual(renamed['name'], 'Реальное Имя')

        kept = db.upsert_passive_max_person('m-100', 'Другое Имя', team_id=self.team1)
        self.assertEqual(kept['id'], first['id'])
        self.assertEqual(kept['name'], 'Реальное Имя')
        self.assertIsNone(kept['username'])
        self.assertIsNone(kept['tg_id'])

    def test_team_mismatch_and_missing_team_rules(self):
        self.assertIsNone(db.upsert_passive_max_person('m-1', 'Имя', team_id=None))
        row = db.upsert_passive_max_person('m-1', 'Имя', team_id=self.team1)
        self.assertIsNotNone(row)
        self.assertIsNone(db.upsert_passive_max_person('m-1', 'Имя', team_id=self.team2))
        same_team_no_tid = db.upsert_passive_max_person('m-1', None, team_id=None)
        self.assertEqual(same_team_no_tid['id'], row['id'])
        self.assertEqual(db.get_person(row['id'])['team_id'], self.team1)

    def test_positional_call_strips_id_and_getter(self):
        row = db.upsert_passive_max_person('  m-pos  ', 'Макс', team_id=self.team1)
        self.assertIsNotNone(row)
        self.assertEqual(row['max_user_id'], 'm-pos')
        self.assertEqual(db.get_person_by_max_user_id('  m-pos ')['id'], row['id'])
        self.assertIsNone(db.get_person_by_max_user_id('   '))
        self.assertIsNone(db.get_person_by_max_user_id(''))

    def test_max_person_long_name_capped_at_80(self):
        row = db.upsert_passive_max_person('m-long', 'Я' * 150, team_id=self.team1)
        self.assertEqual(len(row['name']), 80)


class MergeAndLinkTests(SecDbTestCase):
    def test_merge_people_in_rejects_cross_team_and_rolls_back(self):
        src = db.add_person(self.team1, 'Источник', 'srcnick', [('sound', 'responsible')])
        dst = db.add_person(self.team2, 'Цель', 'dstnick', [])
        db.add_person_by_tg_id(self.team1, 555001)

        with self.assertRaises(ValueError):
            with db.conn() as c:
                db._merge_people_in(c, src, dst)

        self.assertIsNotNone(db.get_person(src))
        self.assertEqual(db.skill_level(src, 'sound'), 'responsible')
        self.assertEqual(db.skills_of(dst), [])
        with self.assertRaises(ValueError):
            with db.conn() as c:
                db._merge_people_in(c, src, 999999)
        self.assertIsNotNone(db.get_person(src))

    def test_link_person_duplicate_merge_stays_within_team(self):
        t1_bound = db.add_person(self.team1, 'Общий ник', 'sharednick', [])
        with db.conn() as c:
            c.execute("UPDATE people SET tg_id = ? WHERE id = ?", (777001, t1_bound))
        t2_free = db.add_person(
            self.team2, 'Тёзка в другой команде', 'sharednick', [('camera', 'responsible')]
        )

        linked = db.link_person(777001, 'sharednick', 'Общий ник')
        self.assertEqual(linked['id'], t1_bound)
        self.assertIsNotNone(db.get_person(t2_free))
        self.assertEqual(db.get_person(t2_free)['team_id'], self.team2)
        self.assertEqual(db.skill_level(t2_free, 'camera'), 'responsible')

    def test_link_person_without_team_id_refuses_ambiguous_cross_team_nick(self):
        p1 = db.add_person(self.team1, 'Первый', 'same_nick', [])
        p2 = db.add_person(self.team2, 'Второй', 'same_nick', [])

        self.assertIsNone(db.link_person(888001, 'same_nick', 'Незнакомец'))
        self.assertIsNone(db.get_person(p1)['tg_id'])
        self.assertIsNone(db.get_person(p2)['tg_id'])

        explicit = db.link_person(888001, 'same_nick', 'Незнакомец', team_id=self.team2)
        self.assertEqual(explicit['id'], p2)
        self.assertIsNone(db.get_person(p1)['tg_id'])

    def test_link_person_without_team_id_binds_single_team_deterministically(self):
        low_id = db.add_person(self.team1, 'Первый по id', 'nick_a', [])
        with db.conn() as c:
            c.execute(
                "INSERT INTO people (team_id, name, username) VALUES (?, ?, ?)",
                (self.team1, 'С навыками', 'nick_a'),
            )
            with_skills = c.execute(
                "SELECT id FROM people WHERE name = ?", ('С навыками',)
            ).fetchone()['id']
            c.execute(
                "INSERT INTO skills (person_id, role) VALUES (?, 'sound')", (with_skills,)
            )
            c.execute(
                "INSERT INTO skills (person_id, role) VALUES (?, 'light')", (with_skills,)
            )

        linked = db.link_person(888002, 'NICK_A', 'Имя')
        self.assertEqual(linked['id'], with_skills)
        self.assertIsNone(db.get_person(low_id)['tg_id'])

    def test_link_person_with_team_id_filter_scopes_by_nick(self):
        p1 = db.add_person(self.team1, 'Один', 'scoped_nick', [])
        p2 = db.add_person(self.team2, 'Два', 'scoped_nick', [])
        linked = db.link_person(888003, 'scoped_nick', 'Имя', team_id=self.team2)
        self.assertEqual(linked['id'], p2)
        self.assertIsNone(db.get_person(p1)['tg_id'])


class NameCapTests(SecDbTestCase):
    def test_upsert_passive_person_caps_name_at_80(self):
        long_name = 'Д' * 200
        row = db.upsert_passive_person(self.team1, 900001, 'capuser', long_name)
        self.assertEqual(len(row['name']), 80)
        self.assertEqual(row['name'], long_name[:80])

        placeholder = db.add_person_by_tg_id(self.team1, 900002)
        row2 = db.upsert_passive_person(self.team1, 900002, 'capuser2', long_name)
        self.assertEqual(row2['id'], placeholder)
        self.assertEqual(len(row2['name']), 80)

        db.add_person(self.team1, 'id 123', 'capnick2', [])
        matched = db.upsert_passive_person(self.team1, 900004, 'capnick2', long_name)
        self.assertEqual(matched['tg_id'], 900004)
        self.assertEqual(len(matched['name']), 80)

    def test_link_person_caps_name_at_80(self):
        long_name = 'Ф' * 180
        pid = db.add_person(self.team1, 'id 123', 'longnick', [])
        linked = db.link_person(900010, 'longnick', long_name)
        self.assertEqual(linked['id'], pid)
        self.assertEqual(linked['name'], long_name[:80])

        linked_by_id = db.link_person(900010, 'longnick', 'Е' * 190)
        self.assertEqual(len(linked_by_id['name']), 80)


class DbPermissionsTests(unittest.TestCase):
    def test_init_sets_db_file_mode_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'secure.db')
            with patch.object(db, 'DB_PATH', path):
                db.init()
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                os.chmod(path, 0o644)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
                db.init()
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

if __name__ == '__main__':
    unittest.main()
