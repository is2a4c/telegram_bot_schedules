import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db
import scheduler


class PointsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        db.add_role(self.team, '🎧', 'Звук', 1, plural='Звук', key='sound')
        self.a = db.add_person(self.team, 'Аня', None, [('sound', True)])
        self.b = db.add_person(self.team, 'Борис', None, [('sound', True)])

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def _serve(self, iso, person_id, status='confirmed'):
        sid = db.create_schedule(self.team, iso)
        db.put_assignment(sid, 'sound', 0, person_id, status)
        return sid

    def test_month_points_counts_only_confirmed_in_month(self):
        self._serve('2026-10-31', self.a)                  # прошлый месяц
        self._serve('2026-11-05', self.a, 'confirmed')
        self._serve('2026-11-12', self.b, 'pending')
        self._serve('2026-11-19', self.a, 'declined')
        self._serve('2026-11-26', None, 'vacant')

        self.assertEqual(db.month_points(self.team, '2026-11-15'), {self.a: 1})
        self.assertEqual(db.total_points(self.team), {self.a: 2})
        self.assertEqual(db.person_points(self.a, '2026-11-15'), (1, 2))

    def test_month_starts_from_zero(self):
        for iso in ('2026-10-10', '2026-10-17', '2026-10-24'):
            self._serve(iso, self.a)

        self.assertEqual(db.month_points(self.team, '2026-11-01'), {})
        self.assertEqual(db.total_points(self.team), {self.a: 3})

    def test_rank_prefers_fewer_month_points_and_keeps_high_scorer(self):
        self._serve('2026-11-08', self.a)

        candidates = scheduler.rank_candidates(
            self.team, 'sound', '2026-11-15', busy=set()
        )
        self.assertEqual([p['id'] for p in candidates], [self.b, self.a])

        # мягкий приоритет: человек с баллами всё равно остаётся кандидатом
        only_a = scheduler.rank_candidates(
            self.team, 'sound', '2026-11-15', busy={self.b}
        )
        self.assertEqual([p['id'] for p in only_a], [self.a])

    def test_draft_spreads_load_across_month(self):
        self._serve('2026-11-08', self.a)

        sid = scheduler.build_draft(self.team, '2026-11-15')

        rows = db.assignments_of(sid)
        self.assertEqual(rows[0]['person_id'], self.b)
        self.assertEqual(db.month_points(self.team, '2026-11-15'), {self.a: 1})

        db.set_assignment_status(rows[0]['id'], 'confirmed')
        self.assertEqual(
            db.month_points(self.team, '2026-11-15'), {self.a: 1, self.b: 1}
        )


if __name__ == '__main__':
    unittest.main()
