import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db
import scheduler


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.words = db.add_role(self.team, '🔠', 'Слова', 1, key='words')
        self.iso = (date.today() + timedelta(days=7)).isoformat()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_matching_avoids_greedy_dead_end(self):
        both = db.add_person(self.team, 'Умеет обе', None, [('sound', 'responsible'), ('words', 'responsible')])
        only_sound = db.add_person(self.team, 'Только звук', None, [('sound', 'responsible')])

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)

        self.assertEqual({r['person_id'] for r in rows}, {both, only_sound})
        self.assertTrue(all(r['status'] == 'pending' for r in rows))
        self.assertEqual({r['role'] for r in rows}, {'sound', 'words'})

    def test_matching_covers_multiple_slots_without_duplicates(self):
        db.update_role(self.team, self.sound, slots=2)
        first = db.add_person(self.team, 'Первый', None, [('sound', 'responsible')])
        second = db.add_person(self.team, 'Второй', None, [('sound', 'responsible')])
        words = db.add_person(self.team, 'Слова', None, [('words', 'responsible')])

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)

        self.assertEqual(len(rows), 3)
        self.assertEqual({r['person_id'] for r in rows}, {first, second, words})
        self.assertEqual(len({r['slot'] for r in rows if r['role'] == 'sound'}), 2)

    def test_matching_keeps_responsibles_out_of_trainee_pool(self):
        lead = db.add_person(self.team, 'Ведущий', None, [('sound', 'responsible')])
        other_words = db.add_person(self.team, 'Другие слова', None, [('words', 'responsible')])
        trainee = db.add_person(self.team, 'Стажёр', None, [])
        db.set_skill(trainee, 'words', 'trainee')

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)

        self.assertEqual(rows[0]['person_id'], lead)
        self.assertEqual(rows[0]['kind'], 'responsible')
        trainee_row = next(r for r in rows if r['kind'] == 'trainee')
        self.assertEqual(trainee_row['person_id'], trainee)
        self.assertEqual(trainee_row['role'], 'words')
        self.assertEqual(trainee_row['slot'], 0)
        self.assertEqual(rows[1]['person_id'], other_words)

    def test_matching_reports_missing_instead_of_reusing_person(self):
        only = db.add_person(self.team, 'Единственный', None, [('sound', 'responsible'), ('words', 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, only, 'pending')
        db.put_assignment(sid, self.words, 0, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)

        words_row = next(row for row in db.assignments_of(sid) if row['role'] == 'words')
        self.assertEqual(words_row['status'], 'vacant')
        self.assertEqual(db.assignments_of(sid)[0]['person_id'], only)

    def test_rebuild_keeps_confirmed_trainee_out_of_responsible_pool(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [('sound', 'responsible'), ('words', 'responsible')])
        db.set_skill(trainee, 'sound', 'trainee')
        words = db.add_person(self.team, 'Слова', None, [('words', 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, trainee, 'confirmed', kind='trainee')
        db.put_assignment(sid, self.words, 0, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        promoted = next(row for row in rows if row['role'] == 'sound' and row['kind'] == 'responsible')
        self.assertEqual(promoted['person_id'], trainee)
        self.assertEqual(promoted['status'], 'pending')
        self.assertFalse(any(row['kind'] == 'trainee' for row in rows))
        self.assertIn(words, {r['person_id'] for r in rows if r['kind'] == 'responsible'})

    def test_growing_role_slots_does_not_overwrite_trainees(self):
        lead1 = db.add_person(self.team, 'Ведущий 1', None, [('sound', 'responsible')])
        lead2 = db.add_person(self.team, 'Ведущий 2', None, [('sound', 'responsible')])
        db.add_person(self.team, 'Слова', None, [('words', 'responsible')])
        kept = db.add_person(self.team, 'Стажёр 1', None, [])
        db.set_skill(kept, self.sound, 'trainee')
        extra = db.add_person(self.team, 'Стажёр 2', None, [])
        db.set_skill(extra, self.sound, 'trainee')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, lead1, 'confirmed')
        db.put_assignment(sid, self.sound, 1, kept, 'confirmed', kind='trainee', reserved=True)

        # Роль расширили с одного места до двух: стажёр остаётся на своём месте.
        db.update_role(self.team, self.sound, slots=2)
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        self.assertFalse(any(row['status'] == 'vacant' for row in rows))
        leads = [r for r in rows if r['kind'] == 'responsible' and r['role'] == 'sound']
        trainees = [r for r in rows if r['kind'] == 'trainee']
        self.assertEqual({r['person_id'] for r in leads}, {lead1, lead2})
        self.assertEqual({r['person_id'] for r in trainees}, {kept, extra})

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)
        trainees = [r for r in rows if r['kind'] == 'trainee']
        self.assertEqual({r['person_id'] for r in trainees}, {kept, extra})
        self.assertEqual(len({r['slot'] for r in trainees}), 2)

    def test_rebuild_does_not_duplicate_pending_trainees(self):
        lead = db.add_person(self.team, 'Ведущий', None, [('sound', 'responsible')])
        trainee = db.add_person(self.team, 'Стажёр', None, [])
        db.set_skill(trainee, self.sound, 'trainee')

        sid = scheduler.build_draft(self.team, self.iso)
        first_rows = db.assignments_of(sid)
        self.assertEqual(len([r for r in first_rows if r['kind'] == 'trainee']), 1)

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        second_rows = db.assignments_of(sid)
        self.assertEqual(len(second_rows), len(first_rows))
        self.assertEqual(
            [r['person_id'] for r in second_rows if r['kind'] == 'trainee'], [trainee]
        )

        scheduler.build_draft(self.team, self.iso, keep_confirmed=False)
        self.assertEqual(len(db.assignments_of(sid)), len(first_rows))
        sound_lead = next(
            r for r in db.assignments_of(sid) if r['role'] == 'sound' and r['kind'] == 'responsible'
        )
        self.assertEqual(sound_lead['person_id'], lead)

    def test_auto_assign_keeps_confirmed_trainee_out_of_pool(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [])
        db.set_skill(trainee, 'sound', 'trainee')
        other_lead = db.add_person(self.team, 'Другой ведущий', None, [('sound', 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, trainee, 'confirmed', kind='trainee')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        self.assertTrue(any(row['role'] == 'words' and row['status'] == 'vacant' for row in rows))
        self.assertIn(other_lead, {r['person_id'] for r in rows if r['kind'] == 'responsible' and r['role'] == 'sound'})
        self.assertIn(trainee, {r['person_id'] for r in rows if r['kind'] == 'trainee'})
        self.assertNotIn(trainee, {r['person_id'] for r in rows if r['kind'] == 'responsible'})

    def test_auto_assign_promotes_free_trainee_when_no_responsible_available(self):
        trainee = db.add_person(self.team, 'Стажёр', None, [('words', 'responsible')])
        db.set_skill(trainee, 'sound', 'trainee')
        db.set_active(db.add_person(self.team, 'Чужой', None, []), True)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, trainee, 'pending', kind='trainee')
        db.put_assignment(sid, self.words, 0, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        self.assertEqual(sum(row['status'] == 'vacant' for row in rows), 1)
        self.assertEqual(len({row['person_id'] for row in rows if row['person_id']}), 1)
        sound_rows = [r for r in rows if r['role'] == 'sound']
        self.assertEqual(len(sound_rows), 1)
        self.assertEqual(sound_rows[0]['person_id'], trainee)
        self.assertEqual(sound_rows[0]['kind'], 'responsible')
        self.assertEqual(sound_rows[0]['status'], 'pending')

    def test_matching_uses_auto_assign_optimization_too(self):
        both = db.add_person(self.team, 'Умеет обе', None, [('sound', 'responsible'), ('words', 'responsible')])
        only_sound = db.add_person(self.team, 'Только звук', None, [('sound', 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, both, 'pending')
        db.put_assignment(sid, self.words, 0, None, 'vacant')

        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)

        self.assertFalse(any(row['status'] == 'vacant' for row in db.assignments_of(sid)))
        self.assertEqual({r['person_id'] for r in db.assignments_of(sid)}, {both, only_sound})

    def test_shrinking_role_slots_removes_ghost_assignments(self):
        db.update_role(self.team, self.sound, slots=2)
        first = db.add_person(self.team, 'Первый', None, [('sound', 'responsible')])
        second = db.add_person(self.team, 'Второй', None, [('sound', 'responsible'), ('words', 'responsible')])
        sid = scheduler.build_draft(self.team, self.iso)
        self.assertEqual(len(db.assignments_of(sid)), 3)

        db.update_role(self.team, self.sound, slots=1)
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        rows = db.assignments_of(sid)

        self.assertEqual(len(rows), 2)
        self.assertEqual({r['person_id'] for r in rows}, {first, second})
        self.assertEqual({r['role'] for r in rows if r['person_id'] == second}, {'words'})

    def test_render_published_hides_vacant_trainees(self):
        db.add_person(self.team, 'Ведущий', None, [('sound', 'responsible')])
        sid = scheduler.build_draft(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, None, 'vacant', kind='trainee')
        db.set_schedule_status(sid, 'published')

        final_text = scheduler.render(sid, draft=False)
        self.assertNotIn('стажёр', final_text)
        self.assertNotIn('↳', final_text)
        self.assertNotIn('стажёр', scheduler.render(sid, draft=True).lower())


if __name__ == '__main__':
    unittest.main()
