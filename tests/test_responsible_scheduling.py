import os
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db
import scheduler


class ResponsibleSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.words = db.add_role(self.team, '🔠', 'Слова', 1, key='words')
        self.base = date.today() + timedelta(days=7)
        self.iso = self.base.isoformat()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def publish(self, iso, lead=None, trainee=None):
        sid = db.create_schedule(self.team, iso)
        db.put_assignment(sid, self.sound, 0, lead, 'confirmed' if lead else 'vacant')
        if trainee:
            db.put_assignment(sid, self.words, 0, trainee, 'confirmed', kind='trainee')
        db.set_schedule_status(sid, 'published')
        return sid

    def test_skills_require_explicit_mastery_and_trainee_moves_between_roles(self):
        person = db.add_person(self.team, 'Аня', None, [('sound', 'responsible')])
        self.assertEqual(db.skill_level(person, self.sound), 'responsible')

        db.set_skill(person, self.sound, 'trainee')
        self.assertEqual(db.skill_level(person, self.sound), 'trainee')
        db.set_skill(person, self.words, 'trainee')
        self.assertEqual(db.skill_level(person, self.words), 'trainee')
        self.assertIsNone(db.skill_level(person, self.sound))
        with self.assertRaises(ValueError):
            db.set_skill(person, self.sound, True)

        db.set_skill(person, self.sound, 'responsible')
        db.set_skill(person, self.words, 'trainee')
        self.assertEqual(db.skill_level(person, self.words), 'trainee')

    def test_rank_candidates_prefers_longer_rest_and_excludes_unavailable(self):
        rested = db.add_person(self.team, 'Отдохнувший', None, [('sound', 'responsible')])
        recent = db.add_person(self.team, 'Недавний', None, [('sound', 'responsible')])
        middle = db.add_person(self.team, 'Средний', None, [('sound', 'responsible')])
        declined = db.add_person(self.team, 'Отказался', None, [('sound', 'responsible')])
        self.publish((self.base - timedelta(days=14)).isoformat(), lead=middle)
        self.publish((self.base - timedelta(days=7)).isoformat(), lead=recent)

        ranked = scheduler.rank_candidates(
            self.team, self.sound, self.iso,
            busy={declined}, declined={declined},
        )
        self.assertEqual([p['id'] for p in ranked], [rested, middle, recent])

    def test_service_gaps_count_missed_services_from_history(self):
        lead = db.add_person(self.team, 'Ведущий', None, [('sound', 'responsible')])
        other = db.add_person(self.team, 'Другой', None, [('sound', 'responsible')])
        rested = db.add_person(self.team, 'Отдыхающий', None, [])
        first = (self.base - timedelta(days=14)).isoformat()
        second = (self.base - timedelta(days=7)).isoformat()
        third = self.iso
        after = (self.base + timedelta(days=7)).isoformat()

        self.assertEqual(
            db.service_gaps(self.team, self.iso), {lead: 0, other: 0, rested: 0}
        )

        self.publish(first, lead=lead)
        gaps = db.service_gaps(self.team, second)
        self.assertEqual(gaps[lead], 0)
        self.assertEqual(gaps[other], 1)
        self.assertEqual(gaps[rested], 1)

        self.publish(second, lead=other)
        sid = self.publish(third, lead=other)
        gaps = db.service_gaps(self.team, after)
        self.assertEqual(gaps[lead], 2)
        self.assertEqual(gaps[other], 0)
        self.assertEqual(gaps[rested], 3)

        db.delete_schedule(sid)
        gaps = db.service_gaps(self.team, after)
        self.assertEqual(gaps[lead], 1)
        self.assertEqual(gaps[other], 0)
        self.assertEqual(gaps[rested], 2)

    def test_service_gaps_counts_exact_misses_and_ignores_unpublished(self):
        served = db.add_person(self.team, 'Служащий', None, [('sound', 'responsible')])
        for i in range(6):
            self.publish((self.base - timedelta(days=56 - 7 * i)).isoformat(), lead=served)
        self.publish((self.base - timedelta(days=7)).isoformat())
        rested = db.add_person(self.team, 'Отдыхающий', None, [('sound', 'responsible')])
        pending = db.add_person(self.team, 'Ожидает', None, [('sound', 'responsible')])
        draft_sid = db.create_schedule(self.team, (self.base - timedelta(days=1)).isoformat())
        db.put_assignment(draft_sid, self.sound, 0, pending, 'pending')

        gaps = db.service_gaps(self.team, self.iso)

        self.assertEqual(gaps[served], 1)
        self.assertEqual(gaps[rested], 7)
        self.assertEqual(gaps[pending], 7)

        db.set_assignment_status(db.assignments_of(draft_sid)[0]['id'], 'confirmed')
        db.set_schedule_status(draft_sid, 'published')
        self.assertEqual(db.service_gaps(self.team, self.iso)[pending], 0)
        self.assertEqual(db.service_gaps(self.team, self.iso)[served], 2)

    def test_missed_services_text_pluralization(self):
        self.assertEqual(scheduler.missed_services_text(0), '')
        self.assertEqual(scheduler.missed_services_text(1), 'Прошлое событие — без тебя.')
        self.assertEqual(scheduler.missed_services_text(3), 'Последние 3 события — без тебя.')
        self.assertEqual(scheduler.missed_services_text(5), 'Последние 5 событий — без тебя.')
        self.assertEqual(scheduler.missed_services_text(21), 'Последние 21 событие — без тебя.')
        self.assertEqual(scheduler.missed_services_text(22), 'Последние 22 события — без тебя.')

    def test_draft_assigns_leads_before_trainees(self):
        lead = db.add_person(self.team, 'Ведущий', None, [('sound', 'responsible'), ('words', 'responsible')])
        other_lead = db.add_person(self.team, 'Другой ведущий', None, [('words', 'responsible')])
        trainee = db.add_person(self.team, 'Стажёр', None, [])
        db.set_skill(trainee, 'words', 'trainee')
        second_trainee = db.add_person(self.team, 'Второй стажёр', None, [])
        db.set_skill(second_trainee, 'words', 'trainee')
        self.publish((self.base - timedelta(days=7)).isoformat(), lead=other_lead)

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)
        leads = [r for r in rows if r['kind'] == 'responsible']
        trainees = [r for r in rows if r['kind'] == 'trainee']

        self.assertEqual({r['role']: r['person_id'] for r in leads}, {
            'sound': lead, 'words': other_lead,
        })
        self.assertEqual(len(trainees), 1)
        self.assertEqual(trainees[0]['person_id'], trainee)
        self.assertEqual(trainees[0]['role'], 'words')
        self.assertEqual(len({r['person_id'] for r in rows}), len(rows))

    def test_multi_slot_role_gets_trainee_for_each_lead(self):
        db.update_role(self.team, self.sound, slots=2)
        lead1 = db.add_person(self.team, 'Первый', None, [('sound', 'responsible')])
        lead2 = db.add_person(self.team, 'Второй', None, [('sound', 'responsible')])
        trainee1 = db.add_person(self.team, 'Стажёр 1', None, [])
        trainee2 = db.add_person(self.team, 'Стажёр 2', None, [])
        db.set_skill(trainee1, self.sound, 'trainee')
        db.set_skill(trainee2, self.sound, 'trainee')

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)

        sound_rows = [r for r in rows if r['role'] == 'sound']
        self.assertEqual({r['person_id'] for r in sound_rows if r['kind'] == 'responsible'}, {lead1, lead2})
        self.assertEqual({r['person_id'] for r in sound_rows if r['kind'] == 'trainee'}, {trainee1, trainee2})
        self.assertEqual({r['slot'] for r in sound_rows if r['kind'] == 'responsible'}, {0, 1})
        self.assertEqual({r['slot'] for r in sound_rows if r['kind'] == 'trainee'}, {0, 1})

    def test_rebuild_assignments_preserves_new_columns(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, None, 'confirmed')
        db.put_assignment(
            sid, self.sound, 1, None, 'pending', kind='trainee', source='curator',
        )

        db._rebuild_assignments()

        row = next(r for r in db.assignments_of(sid) if r['kind'] == 'trainee')
        self.assertEqual(row['slot'], 0)
        self.assertEqual(row['source'], 'curator')

    def test_auto_assign_fills_only_unconfirmed_roles_and_skips_declined(self):
        best = db.add_person(self.team, 'Лучший', None, [('sound', 'responsible')])
        declined = db.add_person(self.team, 'Отказался', None, [('sound', 'responsible')])
        confirmed = db.add_person(self.team, 'Подтверждённый', None, [('words', 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, declined, 'pending')
        db.put_assignment(sid, self.words, 0, confirmed, 'confirmed')
        db.add_decline(sid, declined, self.sound)
        self.publish((self.base - timedelta(days=7)).isoformat(), lead=declined)

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        self.assertFalse(any(row['status'] == 'vacant' for row in rows))
        self.assertEqual(rows[0]['person_id'], best)
        self.assertEqual(rows[0]['status'], 'pending')
        self.assertEqual(rows[1]['person_id'], confirmed)

    def test_migration_preserves_old_database(self):
        import sqlite3

        old_path = Path(self.tmp.name) / 'old.db'
        with closing(sqlite3.connect(old_path)) as c, c:
            c.executescript("""
                CREATE TABLE teams (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    group_chat_id INTEGER, group_chat_title TEXT, curator_tg_id INTEGER, created_at TEXT NOT NULL);
                INSERT INTO teams (id, name, created_at) VALUES (1, 'Старая', '2026-01-01');
                CREATE TABLE people (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL, name TEXT NOT NULL,
                    username TEXT, tg_id INTEGER UNIQUE, active INTEGER NOT NULL DEFAULT 1,
                    keyboard_sent INTEGER NOT NULL DEFAULT 0);
                INSERT INTO people (id, team_id, name) VALUES (1, 1, 'Ведущий'), (2, 1, 'Отдыхающий');
                CREATE TABLE roles (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL, key TEXT NOT NULL,
                    emoji TEXT NOT NULL, title TEXT NOT NULL, slots INTEGER NOT NULL DEFAULT 1,
                    plural TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
                    pick_from_serving INTEGER NOT NULL DEFAULT 0, text_input INTEGER NOT NULL DEFAULT 1);
                INSERT INTO roles (team_id, key, emoji, title, slots, plural, text_input)
                    VALUES (1, 'sound', '🎧', 'Звук', 1, 'Звук', 1);
                CREATE TABLE skills (person_id INTEGER NOT NULL, role TEXT NOT NULL,
                    is_primary INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (person_id, role));
                INSERT INTO skills (person_id, role, is_primary) VALUES (1, 'sound', 0);
                CREATE TABLE schedules (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL,
                    date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', UNIQUE (team_id, date));
                INSERT INTO schedules (id, team_id, date, status) VALUES (1, 1, '2026-12-13', 'published');
                CREATE TABLE assignments (id INTEGER PRIMARY KEY, schedule_id INTEGER NOT NULL,
                    role TEXT NOT NULL, slot INTEGER NOT NULL, person_id INTEGER, status TEXT NOT NULL DEFAULT 'pending',
                    asked_at TEXT, reminded_at TEXT, remind_count INTEGER NOT NULL DEFAULT 0,
                    reserved INTEGER NOT NULL DEFAULT 0, text_value TEXT, UNIQUE (schedule_id, role, slot));
                INSERT INTO assignments (schedule_id, role, slot, person_id, status)
                    VALUES (1, 'sound', 0, 1, 'confirmed');
            """)
        with patch.object(db, 'DB_PATH', str(old_path)):
            db.init()
            self.assertEqual(db.skill_level(1, 'sound'), 'responsible')
            self.assertEqual(db.role_by_key(1, 'sound').slots, 1)
            gaps = db.service_gaps(1, '2026-12-20')
            self.assertEqual(gaps[1], 0)
            self.assertEqual(gaps[2], 1)
            db.init()
            self.assertEqual(db.service_gaps(1, '2026-12-20')[2], 1)

    def test_single_team_migration_keeps_publication_columns_after_rebuild(self):
        import sqlite3

        old_path = Path(self.tmp.name) / 'single_team.db'
        with closing(sqlite3.connect(old_path)) as c, c:
            c.executescript("""
                CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    username TEXT, tg_id INTEGER UNIQUE, active INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE roles (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL DEFAULT 1,
                    key TEXT NOT NULL, emoji TEXT NOT NULL, title TEXT NOT NULL,
                    slots INTEGER NOT NULL DEFAULT 1, plural TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0, UNIQUE (team_id, key));
                INSERT INTO roles (key, emoji, title, slots, plural)
                    VALUES ('sound', '🎧', 'Звук', 1, 'Звук');
                CREATE TABLE skills (person_id INTEGER NOT NULL, role TEXT NOT NULL,
                    PRIMARY KEY (person_id, role));
                CREATE TABLE schedules (id INTEGER PRIMARY KEY, date TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'draft', description TEXT);
                INSERT INTO schedules (id, date, status, description)
                    VALUES (1, '2026-12-13', 'published', 'Описание');
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO settings (key, value) VALUES ('publish_chat', '-1001');
            """)
        with patch.object(db, 'DB_PATH', str(old_path)):
            db.init()

            sched = db.get_schedule_by_id(1)
            self.assertEqual(sched['status'], 'published')
            self.assertEqual(sched['description'], 'Описание')
            self.assertEqual(sched['publish_notice_sent'], 0)
            self.assertEqual(db.get_setting(1, 'publish_chat'), '-1001')

            db.save_publication(1, '-1001', 55, '{"sound": []}')
            updated = db.get_schedule_by_id(1)
            self.assertEqual(updated['published_message_id'], 55)
            self.assertEqual(updated['published_chat_id'], '-1001')

            db.init()
            self.assertEqual(db.get_schedule_by_id(1)['published_message_id'], 55)

    def test_poll_timestamp_uses_notification_timezone_clock(self):
        from datetime import datetime

        sid = db.create_schedule(self.team, self.iso)
        person = db.add_person(self.team, 'БезTg', None, [])
        fixed = datetime(2026, 12, 12, 18, 45, 0)
        with patch.object(db, 'local_now', return_value=fixed):
            poll_id = db.create_poll(sid, self.sound, person)
        self.assertEqual(db.get_poll(poll_id)['created_at'], '2026-12-12T18:45:00')


if __name__ == '__main__':
    unittest.main()
