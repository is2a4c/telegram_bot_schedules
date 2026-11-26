import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_add_list_update_remove(self):
        self.assertFalse(db.is_editor(42))
        db.add_editor(42, 'Анна', 'anna')
        self.assertTrue(db.is_editor(42))
        rows = db.all_editors()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['name'], 'Анна')
        self.assertEqual(rows[0]['username'], 'anna')

        db.add_editor(42, 'Анна Б', 'anna_b')
        rows = db.all_editors()
        self.assertEqual(rows[0]['name'], 'Анна Б')
        self.assertEqual(rows[0]['username'], 'anna_b')

        db.remove_editor(42)
        self.assertFalse(db.is_editor(42))
        self.assertEqual(db.all_editors(), [])

    def test_find_person_by_username_across_teams(self):
        team = db.create_team('Test')
        db.add_person(team, 'Иван', 'ivan', [])
        found = db.find_person_by_username('IVAN')
        self.assertIsNotNone(found)
        self.assertEqual(found['name'], 'Иван')
        self.assertIsNone(db.find_person_by_username('nobody'))


if __name__ == '__main__':
    unittest.main()
