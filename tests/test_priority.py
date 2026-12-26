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
import keyboards
from handlers.common import personal_priority_text
from handlers.people import person_text
from handlers.teams import priority_text


class PriorityViewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.rested = db.add_person(self.team, 'Отдыхал', None, [('sound', 'responsible')])
        self.recent = db.add_person(self.team, 'Недавний', None, [('sound', 'responsible')])
        self.inactive = db.add_person(self.team, 'Выключен', None, [('sound', 'responsible')])
        db.set_active(self.inactive, False)
        self.iso = (date.today() + timedelta(days=7)).isoformat()

        past = db.create_schedule(self.team, (date.today() - timedelta(days=7)).isoformat())
        db.put_assignment(past, 'sound', 0, self.recent, 'confirmed')
        db.set_schedule_status(past, 'published')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_priority_text_orders_active_people_by_longest_gap(self):
        text = priority_text(self.team)

        self.assertIn('📊 Приоритет людей', text)
        self.assertIn('не участвовал 1 событие', text)
        self.assertNotIn('Выключен', text)
        self.assertLess(text.index('Отдыхал'), text.index('Недавний'))

    def test_roster_and_person_card_show_gap_instead_of_points(self):
        markup = keyboards.roster(self.team)
        labels = [b.text for row in markup.inline_keyboard for b in row]

        self.assertTrue(any('Отдыхал' in t and '⏳ 1' in t for t in labels))
        self.assertIn('Не участвовал: <b>1</b> событие подряд', person_text(self.rested))
        self.assertNotIn('Баллы', person_text(self.rested))

    def test_personal_priority_text_explains_queue(self):
        self.assertIn('Прошлое событие — без тебя.', personal_priority_text(self.team, self.rested))
        self.assertIn('Ты в приоритете', personal_priority_text(self.team, self.rested))
        self.assertIn('в очереди после тех', personal_priority_text(self.team, self.recent))


if __name__ == '__main__':
    unittest.main()
