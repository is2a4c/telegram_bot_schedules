import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date as date_cls, datetime as real_datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import bot
import db


class FrozenDateTime(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 9, 30, tzinfo=tz)


class FrozenAfterService(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 10, 30, tzinfo=tz)


class FrozenBeforeService(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 9, 50, tzinfo=tz)


class FrozenFiveBeforeService(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 9, 58, tzinfo=tz)


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.role = db.add_role(self.team, '📹', 'Оператор', 1, 'Операторы')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_marks_are_independent_for_each_date(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка камер')
        batteries = db.add_checklist_item(checklist, 'Батареи')
        db.add_checklist_item(checklist, 'Фокус')
        first = db.create_schedule(self.team, '2026-12-06')
        second = db.create_schedule(self.team, '2026-12-13')
        db.add_person_by_tg_id(self.team, 42)

        db.set_checklist_mark(batteries, first, 'ok', 42)

        first_state = {i['id']: i for i in db.checklist_state(checklist, first)}
        second_state = {i['id']: i for i in db.checklist_state(checklist, second)}
        self.assertEqual(first_state[batteries]['status'], 'ok')
        self.assertEqual(first_state[batteries]['marker'], 'id 42')
        self.assertIsNone(second_state[batteries]['status'])

        db.set_checklist_mark(batteries, first, 'issue', 42)
        self.assertEqual(
            {i['id']: i for i in db.checklist_state(checklist, first)}[batteries]['status'],
            'issue',
        )
        db.clear_checklist_mark(batteries, first)
        self.assertIsNone(
            {i['id']: i for i in db.checklist_state(checklist, first)}[batteries]['status']
        )

    def test_delete_role_removes_its_checklists_and_items(self):
        checklist = db.add_checklist(self.team, self.role, 'Роль')
        db.add_checklist_item(checklist, 'Пункт')
        teamwide = db.add_checklist(self.team, None, 'Команда')

        db.delete_role(self.team, self.role)

        self.assertIsNone(db.get_checklist(checklist))
        self.assertIsNotNone(db.get_checklist(teamwide))
        self.assertEqual(db.checklist_state(checklist, None), [])

    def test_delete_checklist_removes_marks(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Пункт')
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.set_checklist_mark(item, schedule, 'ok', 42)

        db.delete_checklist(checklist)

        with db.conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM checklist_marks").fetchone()[0], 0)

    def test_assignment_access_and_role_scope(self):
        person = db.add_person_by_tg_id(self.team, 42)
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')
        stranger = db.add_person_by_tg_id(self.team, 99)

        self.assertTrue(bot.can_mark_checklist(self.team, self.role, schedule, 42))
        self.assertFalse(bot.can_mark_checklist(self.team, self.role, schedule, 99))
        self.assertFalse(bot.can_edit_checklist(self.team, self.role, 42))
        self.assertTrue(bot.assigned_on_checklist(self.team, self.role, '2026-12-06', 42))
        self.assertFalse(bot.assigned_on_checklist(self.team, self.role, '2026-12-13', 42))

        db.add_role_curator(self.team, self.role, 77)
        self.assertTrue(bot.can_edit_checklist(self.team, self.role, 77))
        self.assertFalse(bot.can_edit_checklist(self.team, None, 77))
        self.assertTrue(bot.can_see_checklist(self.team, self.role, 77))
        self.assertFalse(bot.can_see_checklist(self.team, None, 77))
        self.assertTrue(bot.can_mark_checklist(self.team, self.role, schedule, 77))

        db.set_team_curator(self.team, 88)
        self.assertTrue(bot.can_edit_checklist(self.team, None, 88))
        self.assertTrue(bot.can_edit_checklist(self.team, self.role, 88))
        self.assertIsNotNone(stranger)

    def test_upcoming_assignments_report_checklists(self):
        person = db.add_person_by_tg_id(self.team, 42)
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')

        rows = db.upcoming_assignments_for_tg(42, '2026-12-01')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['has_checklists'], 0)
        self.assertFalse(db.has_checklists(self.team, self.role))

        db.add_checklist(self.team, self.role, 'Проверка')
        rows = db.upcoming_assignments_for_tg(42, '2026-12-01')
        self.assertEqual(rows[0]['has_checklists'], 1)
        self.assertTrue(db.has_checklists(self.team, self.role))

    def test_long_issue_list_fits_telegram_limit(self):
        checklist = db.add_checklist(self.team, self.role, 'Длинный чек-лист')
        schedule = db.create_schedule(self.team, '2026-12-06')
        for n in range(40):
            item = db.add_checklist_item(checklist, f'Пункт {n}: ' + 'проверить очень внимательно ' * 8)
            db.set_checklist_mark(item, schedule, 'issue', 42)
        text = bot.checklist_text(
            db.get_checklist(checklist), '2026-12-06',
            db.checklist_state(checklist, schedule), False, True,
        )
        self.assertLessEqual(len(text), 4096)
        self.assertIn('и ещё 28', text)

    def test_checklists_for_role_includes_teamwide(self):
        own = db.add_checklist(self.team, self.role, 'Роль')
        teamwide = db.add_checklist(self.team, None, 'Команда')
        other_role = db.add_role(self.team, '🎧', 'Звук', 1, 'Звук')
        db.add_checklist(self.team, other_role, 'Звук')

        rows = db.checklists_for_role(self.team, self.role)
        self.assertEqual({r['id'] for r in rows}, {own, teamwide})

    def test_edit_item_text(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Старый текст')
        db.update_checklist_item(item, 'Новый текст')
        self.assertEqual(db.get_checklist_item(item)['text'], 'Новый текст')
        self.assertEqual(
            db.checklist_state(checklist, None)[0]['text'], 'Новый текст'
        )

    def test_service_start_by_weekday_and_legacy(self):
        self.assertEqual(db.service_start_times(self.team), {})
        db.set_service_start(self.team, 6, '10:00')
        db.set_service_start(self.team, 3, '18:30')
        self.assertEqual(db.service_start_times(self.team), {3: '18:30', 6: '10:00'})
        self.assertEqual(db.service_start_for(self.team, '2026-11-22'), '10:00')
        self.assertEqual(db.service_start_for(self.team, '2026-11-26'), '18:30')
        self.assertIsNone(db.service_start_for(self.team, '2026-11-23'))

        db.create_schedule(self.team, '2026-11-23')  # понедельник, не день служений
        db.set_setting(self.team, 'service_start_time', '09:00')
        self.assertEqual(db.service_start_times(self.team), {0: '09:00', 6: '09:00'})
        db.set_service_start(self.team, 6, None)
        self.assertEqual(db.service_start_times(self.team), {0: '09:00'})
        db.set_setting(self.team, 'service_start_time', '')
        self.assertEqual(db.service_start_times(self.team), {})

    def test_rule_without_date_lists_configured_days(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.set_checklist_before(checklist, 60)
        text = bot.checklist_text(db.get_checklist(checklist), None, [], False, True)
        self.assertIn('время начала не задано', text)

        db.set_service_start(self.team, 6, '10:00')
        text = bot.checklist_text(db.get_checklist(checklist), None, [], False, True)
        self.assertIn('Вс в 09:00', text)

        # Дата без своего времени (понедельник) не должна прятать правило,
        # которое сработает в другие дни.
        text = bot.checklist_text(db.get_checklist(checklist), '2026-11-23', [], False, True)
        self.assertIn('Вс в 09:00', text)

    def test_parse_clock(self):
        self.assertEqual(bot.parse_clock('9:30'), '09:30')
        self.assertEqual(bot.parse_clock('09.30'), '09:30')
        self.assertEqual(bot.parse_clock('930'), '09:30')
        self.assertEqual(bot.parse_clock('2330'), '23:30')
        self.assertIsNone(bot.parse_clock('24:00'))
        self.assertIsNone(bot.parse_clock('9:70'))
        self.assertIsNone(bot.parse_clock('вечером'))

    def test_send_rule_fixed_and_before_service(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.set_checklist_time(checklist, '09:30')
        self.assertEqual(
            bot.checklist_rule(db.get_checklist(checklist), '10:00'),
            ('09:30', 'в 09:30'),
        )

        db.set_checklist_before(checklist, 60)
        due, label = bot.checklist_rule(db.get_checklist(checklist), '10:00')
        self.assertEqual(due, '09:00')
        self.assertIn('за 60 мин', label)

        due, _ = bot.checklist_rule(db.get_checklist(checklist), None)
        self.assertIsNone(due)

        db.set_checklist_before(checklist, 60)
        due, label = bot.checklist_rule(db.get_checklist(checklist), '22:00')
        self.assertEqual(due, '21:00')
        self.assertIn('вне окна', label)


class ChecklistDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.role = db.add_role(self.team, '📹', 'Оператор', 1, 'Операторы')
        self.today = date_cls.today().isoformat()
        self.schedule = db.create_schedule(self.team, self.today)
        self.person = db.add_person_by_tg_id(self.team, 42)
        db.put_assignment(self.schedule, self.role, 0, self.person, 'confirmed')
        self.checklist = db.add_checklist(self.team, self.role, 'Проверка камер')

    async def asyncTearDown(self):
        bot._checklist_attempts.clear()
        bot._checklist_control_attempts.clear()
        self.path_patch.stop()
        self.tmp.cleanup()

    @contextmanager
    def sending_now(self):
        with patch('bot.sending_allowed', return_value=True), \
                patch('bot.datetime', FrozenDateTime), \
                patch.object(bot.bot, 'send_message', new=AsyncMock()) as send:
            yield send

    async def test_sends_once_at_due_time(self):
        db.set_checklist_time(self.checklist, '09:00')
        with self.sending_now() as send:
            self.assertEqual(await bot.send_checklist_trackers(), 1)
            self.assertEqual(await bot.send_checklist_trackers(), 0)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], 42)
        self.assertIn('Открыть чек-лист', str(send.await_args.kwargs['reply_markup']))

    async def test_sends_by_minutes_before_service(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_before(self.checklist, 60)
        with self.sending_now() as send:
            self.assertEqual(await bot.send_checklist_trackers(), 1)
        send.assert_awaited_once()

    async def test_skips_when_rule_has_no_time_yet(self):
        self.assertEqual(await bot.send_checklist_trackers(), 0)

    async def test_role_checklist_not_sent_to_person_on_other_role(self):
        other = db.add_role(self.team, '🎧', 'Звук', 1, 'Звук')
        db.put_assignment(self.schedule, self.role, 0, None, 'vacant')
        other_person = db.add_person_by_tg_id(self.team, 43)
        db.put_assignment(self.schedule, other, 0, other_person, 'confirmed')
        db.set_checklist_time(self.checklist, '09:00')
        with self.sending_now() as send:
            self.assertEqual(await bot.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    async def test_before_rule_is_not_sent_after_service_started(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_before(self.checklist, 60)
        with patch('bot.sending_allowed', return_value=True), \
                patch('bot.datetime', FrozenAfterService), \
                patch.object(bot.bot, 'send_message', new=AsyncMock()) as send:
            self.assertEqual(await bot.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    async def test_failed_send_is_not_retried_after_restart(self):
        db.set_checklist_time(self.checklist, '09:00')
        db.mark_checklist_failed(self.checklist, self.schedule, 42)
        with self.sending_now() as send:
            self.assertEqual(await bot.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    @contextmanager
    def control_at(self, frozen):
        with patch('bot.sending_allowed', return_value=True), \
                patch('bot.datetime', frozen), \
                patch.object(bot.bot, 'send_message', new=AsyncMock()) as send, \
                patch.object(bot, 'notify_team', new=AsyncMock()) as notify:
            yield send, notify

    def prepare_control(self, marked=None):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_time(self.checklist, '09:00')
        db.mark_checklist_sent(
            self.checklist, self.schedule, 42,
            when=f'{date_cls.today().isoformat()}T08:00:00',
        )
        item = db.add_checklist_item(self.checklist, 'Батареи')
        if marked:
            db.set_checklist_mark(item, self.schedule, marked, 42)

    async def test_reminds_about_unmarked_checklist_before_service(self):
        self.prepare_control()
        with self.control_at(FrozenDateTime) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 1)
            self.assertEqual(await bot.send_checklist_controls(), 0)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], 42)
        self.assertIn('Не отмечено: 1 из 1', send.await_args.args[1])
        notify.assert_not_awaited()

    async def test_no_reminder_when_checklist_is_marked(self):
        self.prepare_control(marked='ok')
        with self.control_at(FrozenDateTime) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 0)
        send.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_escalates_to_curator_before_service_start(self):
        self.prepare_control()
        with self.control_at(FrozenBeforeService) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 2)
            self.assertEqual(await bot.send_checklist_controls(), 0)
        send.assert_awaited_once()
        notify.assert_awaited_once()
        self.assertEqual(notify.await_args.kwargs['role'], self.role)
        self.assertIn('не отмечено 1 из 1', notify.await_args.args[1])

    async def test_escalation_reports_issue_even_when_all_items_marked(self):
        self.prepare_control(marked='issue')
        with self.control_at(FrozenBeforeService) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 1)
        send.assert_not_awaited()
        notify.assert_awaited_once()
        self.assertIn('проблем: 1', notify.await_args.args[1])

    async def test_no_control_without_service_start(self):
        db.set_checklist_time(self.checklist, '09:00')
        db.mark_checklist_sent(
            self.checklist, self.schedule, 42,
            when=f'{date_cls.today().isoformat()}T08:00:00',
        )
        db.add_checklist_item(self.checklist, 'Батареи')
        with self.control_at(FrozenBeforeService) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 0)
        send.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_one_reminder_per_person_for_multiple_assignments(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        teamwide = db.add_checklist(self.team, None, 'Команда')
        db.mark_checklist_sent(
            teamwide, self.schedule, 42,
            when=f'{date_cls.today().isoformat()}T08:00:00',
        )
        db.add_checklist_item(teamwide, 'Пункт')
        other = db.add_role(self.team, '🎧', 'Звук', 1, 'Звук')
        db.put_assignment(self.schedule, other, 0, self.person, 'confirmed')
        with self.control_at(FrozenDateTime) as (send, _):
            self.assertEqual(await bot.send_checklist_controls(), 1)
        send.assert_awaited_once()

    async def test_grace_does_not_block_escalation(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_time(self.checklist, '09:55')
        db.mark_checklist_sent(
            self.checklist, self.schedule, 42,
            when=f'{date_cls.today().isoformat()}T09:55:00',
        )
        db.add_checklist_item(self.checklist, 'Батареи')
        with self.control_at(FrozenFiveBeforeService) as (send, notify):
            self.assertEqual(await bot.send_checklist_controls(), 1)
        send.assert_not_awaited()
        notify.assert_awaited_once()

    async def test_reminder_attempts_are_capped(self):
        self.prepare_control()
        failing = AsyncMock(side_effect=RuntimeError('blocked'))
        with patch('bot.sending_allowed', return_value=True), \
                patch('bot.datetime', FrozenDateTime), \
                patch.object(bot.bot, 'send_message', new=failing), \
                patch.object(bot, 'notify_team', new=AsyncMock()):
            for _ in range(bot.MAX_CHECKLIST_ATTEMPTS):
                await bot.send_checklist_controls()
            self.assertEqual(await bot.send_checklist_controls(), 0)
        self.assertEqual(failing.await_count, bot.MAX_CHECKLIST_ATTEMPTS)


if __name__ == '__main__':
    unittest.main()
