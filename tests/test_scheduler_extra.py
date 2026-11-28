import os
import sys
import tempfile
import unittest
from datetime import date as date_cls
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db
import scheduler


class SchedulerExtraTests(unittest.TestCase):
    iso = '2026-12-06'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(
            self.team, '🎧', 'Звук', 2, plural='Звуки', key='sound'
        )
        self.band = db.add_role(
            self.team, '🎸', 'Группа', 1, key='band', text_input=True
        )
        self.clean = db.add_role(
            self.team, '🧹', 'Уборка', 1, key='clean'
        )
        db.cycle_role_mode(self.team, self.clean)  # среди уже занятых

        self.a = db.add_person(self.team, 'Аня', 'anya', [('sound', True)])
        self.b = db.add_person(self.team, 'Борис', None, [('sound', False)])
        self.c = db.add_person(self.team, 'Вера', None, [('sound', True)])
        self.d = db.add_person(self.team, 'Глеб', None, [('clean', True)])

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_parse_date_accepts_three_formats(self):
        self.assertEqual(scheduler.parse_date('2026-12-06'), '2026-12-06')
        self.assertEqual(scheduler.parse_date('06.12.2026'), '2026-12-06')

    def test_parse_date_without_year_rolls_to_future(self):
        parsed = scheduler.parse_date('06.12')
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed.endswith('-12-06'))
        self.assertGreaterEqual(parsed, date_cls.today().isoformat())

        passed = scheduler.parse_date('01.01')
        self.assertIsNotNone(passed)
        self.assertTrue(passed.endswith('-01-01'))
        self.assertGreaterEqual(passed, date_cls.today().isoformat())

    def test_parse_date_rejects_invalid_text_and_dates(self):
        self.assertIsNone(scheduler.parse_date('завтра'))
        self.assertIsNone(scheduler.parse_date('31.02.2026'))

    def test_human_date_uses_genitive_month(self):
        self.assertEqual(scheduler.human_date('2026-12-06'), '6 ДЕКАБРЯ')

    def test_learned_scores_add_and_remove_have_opposite_signs(self):
        db.add_signal('manual_add', self.a, 'sound', self.iso)
        db.add_signal('manual_remove', self.b, 'sound', self.iso)
        db.add_signal('decline', self.c, 'sound', self.iso)

        scores = scheduler.learned_scores(self.team, 'sound', self.iso)
        self.assertGreater(scores[self.a], 0)
        self.assertLess(scores[self.b], 0)
        self.assertLess(scores[self.c], 0)

    def test_learned_scores_fade_with_distance(self):
        db.add_signal('manual_add', self.a, 'sound', '2026-12-05')
        db.add_signal('manual_add', self.b, 'sound', '2026-06-05')

        scores = scheduler.learned_scores(self.team, 'sound', self.iso)
        self.assertGreater(scores[self.a], scores[self.b])

    def test_explain_only_for_strong_signals(self):
        db.add_signal('manual_add', self.a, 'sound', self.iso)
        db.add_signal('manual_remove', self.b, 'sound', self.iso)

        self.assertEqual(
            scheduler.explain(self.team, 'sound', self.iso, self.a),
            'ты сам его сюда ставил',
        )
        self.assertEqual(
            scheduler.explain(self.team, 'sound', self.iso, self.b),
            'ты его отсюда убирал или он отказывался',
        )
        self.assertEqual(scheduler.explain(self.team, 'sound', self.iso, self.c), '')

    def test_rank_candidates_keeps_primary_before_substitute(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.b, 'confirmed')
        db.set_assignment_status(
            db.assignments_of(sid)[0]['id'], 'confirmed'
        )
        db.add_signal('manual_add', self.b, 'sound', self.iso)

        ranked = scheduler.rank_candidates(
            self.team, 'sound', self.iso, busy=set()
        )
        self.assertTrue(ranked[0]['is_primary'])
        self.assertIn(self.b, [p['id'] for p in ranked])

    def test_rank_candidates_excludes_busy_and_declined(self):
        ranked = scheduler.rank_candidates(
            self.team, 'sound', self.iso, busy={self.a}, declined={self.c}
        )
        self.assertEqual([p['id'] for p in ranked], [self.b])

    def test_pick_from_serving_role_needs_busy_people(self):
        self.assertEqual(
            scheduler.rank_candidates(self.team, 'clean', self.iso, busy=set()), []
        )
        ranked = scheduler.rank_candidates(
            self.team, 'clean', self.iso, busy={self.d}
        )
        self.assertEqual([p['id'] for p in ranked], [self.d])

    def test_build_draft_fills_normal_roles(self):
        sid = scheduler.build_draft(self.team, self.iso)
        rows = [a for a in db.assignments_of(sid) if a['role'] == 'sound']
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(a['status'] == 'pending' for a in rows))
        self.assertEqual(len({a['person_id'] for a in rows}), 2)

    def test_build_draft_keeps_confirmed_text_only_when_asked(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'band', 0, None, 'confirmed', text_value='Илья')

        kept = scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        band = [a for a in db.assignments_of(kept) if a['role'] == 'band'][0]
        self.assertEqual(band['text_value'], 'Илья')
        self.assertEqual(band['status'], 'confirmed')

        db.put_assignment(sid, 'band', 0, None, 'confirmed', text_value='Илья')
        rebuilt = scheduler.build_draft(self.team, self.iso)
        band = [a for a in db.assignments_of(rebuilt) if a['role'] == 'band'][0]
        self.assertIsNone(band['text_value'])
        self.assertEqual(band['status'], 'vacant')

    def test_build_draft_leaves_vacant_when_no_candidates(self):
        for person in (self.a, self.b, self.c):
            db.drop_skill(person, 'sound')

        sid = scheduler.build_draft(self.team, self.iso)
        rows = [a for a in db.assignments_of(sid) if a['role'] == 'sound']
        self.assertTrue(all(a['status'] == 'vacant' for a in rows))

    def test_open_slots_ignores_confirmed_and_reserved(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'confirmed')
        db.put_assignment(sid, 'sound', 1, self.b, 'pending')
        self.assertEqual(scheduler.open_slots(sid, 'sound'), [1])

        db.put_assignment(sid, 'sound', 1, self.b, 'pending', reserved=True)
        self.assertEqual(scheduler.open_slots(sid, 'sound'), [])

    def test_open_slots_unknown_schedule_or_role(self):
        self.assertEqual(scheduler.open_slots(999, 'sound'), [])
        sid = db.create_schedule(self.team, self.iso)
        self.assertEqual(scheduler.open_slots(sid, 'нет-такой'), [])

    def test_broadcast_does_not_count_pending_as_busy(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'pending')

        candidates = scheduler.broadcast_candidates(self.team, 'sound', self.iso)
        self.assertEqual({p['id'] for p in candidates}, {self.a, self.b, self.c})

    def test_broadcast_skips_confirmed_and_text_roles(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'confirmed')

        candidates = scheduler.broadcast_candidates(self.team, 'sound', self.iso)
        self.assertNotIn(self.a, [p['id'] for p in candidates])
        self.assertEqual(scheduler.broadcast_candidates(self.team, 'band', self.iso), [])

    def test_broadcast_for_serving_role_uses_busy_people(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.d, 'pending')
        # Глеб не умеет звук; добавим навык, чтобы он считался занятым
        db.set_skill(self.d, 'sound', True)

        candidates = scheduler.broadcast_candidates(self.team, 'clean', self.iso)
        self.assertEqual([p['id'] for p in candidates], [self.d])

    def test_render_plain_and_draft(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'confirmed')
        db.put_assignment(sid, 'sound', 1, None, 'vacant')
        db.put_assignment(sid, 'band', 0, None, 'confirmed', text_value='Илья')

        text = scheduler.render(sid)
        self.assertIn('РАСПИСАНИЕ НА 6 ДЕКАБРЯ', text)
        self.assertIn('🎧 Звуки:', text)
        self.assertIn('Аня @anya', text)
        self.assertIn('— нужен человек —', text)
        self.assertIn('🎸 Группа • Илья', text)
        self.assertNotIn('❌', text)

        draft = scheduler.render(sid, draft=True)
        self.assertIn('✅', draft)
        self.assertIn('⚠️', draft)

    def test_promotion_hints_need_two_manual_adds(self):
        db.add_signal('manual_add', self.b, 'sound', self.iso)
        db.add_signal('manual_add', self.b, 'sound', '2026-11-29')
        db.add_signal('manual_add', self.a, 'sound', self.iso)

        hints = scheduler.promotion_hints(self.team)
        self.assertEqual(len(hints), 1)
        role, name, count = hints[0]
        self.assertEqual((role.key, name, count), ('sound', 'Борис', 2))

    def test_learned_summary_lists_signals(self):
        # learned_summary считает от сегодняшней даты, поэтому сигнал тоже сегодняшний
        db.add_signal('manual_add', self.a, 'sound', date_cls.today().isoformat())
        summary = scheduler.learned_summary(self.team)
        self.assertEqual(len(summary), 1)
        role, rows = summary[0]
        self.assertEqual(role.key, 'sound')
        self.assertEqual(rows[0][0], 'Аня')
        self.assertGreater(rows[0][1], 0)


if __name__ == '__main__':
    unittest.main()
