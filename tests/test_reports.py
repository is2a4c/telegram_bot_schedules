import os
import sys
import tempfile
import unittest
from datetime import date as date_cls
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import auto
import bot
import db


class MonthlyReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.role = db.add_role(self.team, '🎧', 'Звук', 2, 'Звук')
        self.alice = db.add_person_by_tg_id(self.team, 42)
        self.bob = db.add_person_by_tg_id(self.team, 43)
        db.rename(self.alice, 'Алиса')
        db.rename(self.bob, 'Боб')
        schedule = db.create_schedule(self.team, '2026-10-04')
        db.put_assignment(schedule, self.role, 0, self.alice, 'confirmed')
        db.put_assignment(schedule, self.role, 1, None, 'vacant')
        db.add_decline(schedule, self.bob, self.role)

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_sends_previous_month_digest_once(self):
        with patch.object(bot, 'notify_team', new=AsyncMock()) as notify:
            self.assertEqual(await auto.monthly_reports(date_cls(2026, 11, 1)), [self.team])
            text = notify.await_args.args[1]
            self.assertIn('Тест', text)
            self.assertIn('итоги за октябрь', text)
            self.assertIn('Алиса — 1', text)
            self.assertIn('Боб — 1', text)
            self.assertIn('вакансий: 1', text)
            self.assertIn('Без служений: 1 — Боб', text)
            self.assertEqual(await auto.monthly_reports(date_cls(2026, 11, 1)), [])
        self.assertEqual(notify.await_count, 1)

    async def test_report_includes_checklist_summary(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Батареи')
        schedule = db.get_schedule(self.team, '2026-10-04')
        db.set_checklist_mark(item, schedule['id'], 'issue', 42)
        db.mark_checklist_sent(checklist, schedule['id'], 42)

        with patch.object(bot, 'notify_team', new=AsyncMock()) as notify:
            await auto.monthly_reports(date_cls(2026, 11, 1))

        text = notify.await_args.args[1]
        self.assertIn('Чек-листы', text)
        self.assertIn('отправлено 1', text)
        self.assertIn('закрыто 1', text)
        self.assertIn('с проблемами 1', text)

    async def test_catches_up_on_the_second_day(self):
        with patch.object(bot, 'notify_team', new=AsyncMock()) as notify:
            self.assertEqual(await auto.monthly_reports(date_cls(2026, 11, 2)), [self.team])
        notify.assert_awaited_once()

    async def test_does_nothing_after_the_third_day(self):
        with patch.object(bot, 'notify_team', new=AsyncMock()) as notify:
            self.assertEqual(await auto.monthly_reports(date_cls(2026, 11, 4)), [])
        notify.assert_not_awaited()

    def test_previous_month_across_year_boundary(self):
        self.assertEqual(
            auto._previous_month(date_cls(2026, 12, 1)),
            ('2026-11-01', '2026-11-30', '2026-11', 11),
        )


if __name__ == '__main__':
    unittest.main()
