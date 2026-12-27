import os
import sys
import tempfile
import unittest
from datetime import datetime as real_datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import auto
import db


class FrozenSaturdayNoon(real_datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 21, 12, 0)


class AutoTimingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_hours_left_uses_service_start_for_weekday(self):
        db.set_setting(self.team, 'service_start_time', '{"6": "10:00"}')
        with patch('notifications.datetime', FrozenSaturdayNoon):
            self.assertAlmostEqual(auto._hours_left(self.team, '2026-11-22'), 22.0)

    def test_hours_left_falls_back_to_midnight_without_start(self):
        with patch('notifications.datetime', FrozenSaturdayNoon):
            self.assertAlmostEqual(auto._hours_left(self.team, '2026-11-22'), 12.0)


if __name__ == '__main__':
    unittest.main()
