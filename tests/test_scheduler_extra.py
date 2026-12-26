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
            self.team, '🎸', 'Группа', 1, key='band'
        )
        self.clean = db.add_role(
            self.team, '🧹', 'Вспомогательная', 1, key='aux_clean'
        )

        self.a = db.add_person(self.team, 'Аня', 'anya', [('sound', 'responsible')])
        self.b = db.add_person(self.team, 'Борис', None, [('sound', 'responsible')])
        self.c = db.add_person(self.team, 'Вера', None, [('sound', 'responsible')])
        self.d = db.add_person(self.team, 'Глеб', None, [(self.clean, 'responsible')])

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_combine_role_assigns_person_already_serving(self):
        db.drop_skill(self.b, self.sound)
        db.drop_skill(self.c, self.sound)
        db.drop_skill(self.d, self.clean)
        db.set_skill(self.a, self.clean, 'responsible')

        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)
        clean_row = next(r for r in rows if r['role'] == self.clean)
        self.assertEqual(clean_row['status'], 'vacant')
        self.assertIsNone(clean_row['person_id'])

        db.toggle_role_combine(self.team, self.clean)
        sid = scheduler.build_draft(self.team, self.iso)
        rows = db.assignments_of(sid)
        clean_row = next(r for r in rows if r['role'] == self.clean)
        sound_people = {
            r['person_id'] for r in rows
            if r['role'] == self.sound and r['person_id']
        }
        self.assertIsNotNone(clean_row['person_id'])
        self.assertIn(clean_row['person_id'], sound_people)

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

    def test_rank_candidates_ignores_legacy_primary_flag(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.b, 'confirmed')
        db.add_signal('manual_add', self.b, 'sound', self.iso)

        ranked = scheduler.rank_candidates(
            self.team, 'sound', self.iso, busy=set()
        )
        self.assertEqual({p['mastery'] for p in ranked}, {'responsible'})
        self.assertIn(self.b, [p['id'] for p in ranked])

    def test_rank_candidates_excludes_busy_and_declined(self):
        ranked = scheduler.rank_candidates(
            self.team, 'sound', self.iso, busy={self.a}, declined={self.c}
        )
        self.assertEqual([p['id'] for p in ranked], [self.b])

    def test_roles_have_uniform_assignment_rules(self):
        ranked = scheduler.rank_candidates(self.team, self.clean, self.iso, busy=set())
        self.assertEqual([p['id'] for p in ranked], [self.d])

    def test_build_draft_fills_normal_roles(self):
        sid = scheduler.build_draft(self.team, self.iso)
        rows = [a for a in db.assignments_of(sid) if a['role'] == 'sound']
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(a['status'] == 'pending' for a in rows))
        self.assertEqual(len({a['person_id'] for a in rows}), 2)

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

    def test_rank_candidates_includes_pending_people(self):
        candidates = scheduler.rank_candidates(self.team, 'sound', self.iso, busy=set())
        self.assertEqual({p['id'] for p in candidates}, {self.a, self.b, self.c})

    def test_rank_candidates_excludes_busy_people(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'confirmed')

        candidates = scheduler.rank_candidates(self.team, 'sound', self.iso, busy={self.a})
        self.assertNotIn(self.a, [p['id'] for p in candidates])
        self.assertEqual(scheduler.rank_candidates(self.team, 'band', self.iso, busy=set()), [])

    def test_rank_candidates_excludes_busy_people_for_other_roles(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.d, 'pending')
        db.set_skill(self.d, 'sound', 'responsible')

        candidates = scheduler.rank_candidates(self.team, self.clean, self.iso, busy={self.d})
        self.assertEqual(candidates, [])

    def test_render_plain_and_draft(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, 'sound', 0, self.a, 'confirmed')
        db.put_assignment(sid, 'sound', 1, None, 'vacant')
        db.put_assignment(sid, 'band', 0, None, 'vacant')

        text = scheduler.render(sid)
        self.assertIn('РАСПИСАНИЕ НА 6 ДЕКАБРЯ', text)
        self.assertIn('🎧 Звуки:', text)
        self.assertIn('Аня @anya', text)
        self.assertIn('— нужен человек —', text)
        self.assertIn('🎸 Группа • — нужен человек —', text)
        self.assertNotIn('❌', text)

        draft = scheduler.render(sid, draft=True)
        self.assertIn('✅', draft)
        self.assertIn('⚠️', draft)

    def test_promotion_hints_need_two_manual_adds(self):
        db.set_skill(self.b, 'sound', 'trainee')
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


class MinCostFlowTests(unittest.TestCase):
    def test_equal_cost_float_cycle_does_not_hang(self):
        # -1.1 + 1000.0 - 1000.0 в float уменьшает расстояние на 1e-14:
        # прежний SPFA оставлял цикл в previous и вешал сборку расписания.
        graph = scheduler._MinCostFlow(7)
        graph.add(0, 1, 1, 0)
        graph.add(0, 2, 1, 0)
        graph.add(1, 3, 1, -1000.0)
        graph.add(1, 4, 1, -1000.0)
        graph.add(2, 5, 1, -1.1)
        for person in (3, 4, 5):
            graph.add(person, 6, 1, 0)

        self.assertEqual(graph.run(0, 6, 2), 2)


if __name__ == '__main__':
    unittest.main()
