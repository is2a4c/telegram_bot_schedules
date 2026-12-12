import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import date as date_cls, datetime as real_datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import access
import checklists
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


class FrozenAfterReport(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 13, 30, tzinfo=tz)


class FrozenLateReport(real_datetime):
    @classmethod
    def now(cls, tz=None):
        today = date_cls.today()
        return cls(today.year, today.month, today.day, 20, 59, tzinfo=tz)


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

        self.assertTrue(access.can_mark_checklist(self.team, self.role, schedule, 42))
        self.assertFalse(access.can_mark_checklist(self.team, self.role, schedule, 99))
        self.assertFalse(access.can_edit_checklist(self.team, self.role, 42))
        self.assertTrue(checklists.assigned_on_checklist(self.team, self.role, '2026-12-06', 42))
        self.assertFalse(checklists.assigned_on_checklist(self.team, self.role, '2026-12-13', 42))

        db.add_role_curator(self.team, self.role, 77)
        self.assertTrue(access.can_edit_checklist(self.team, self.role, 77))
        self.assertFalse(access.can_edit_checklist(self.team, None, 77))
        self.assertTrue(access.can_see_checklist(self.team, self.role, 77))
        self.assertFalse(access.can_see_checklist(self.team, None, 77))
        self.assertTrue(access.can_mark_checklist(self.team, self.role, schedule, 77))

        db.set_team_curator(self.team, 88)
        self.assertTrue(access.can_edit_checklist(self.team, None, 88))
        self.assertTrue(access.can_edit_checklist(self.team, self.role, 88))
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
        text = checklists.checklist_text(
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

    def test_item_delete_keeps_history(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Пункт')
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.set_checklist_mark(item, schedule, 'ok', 42)

        db.delete_checklist_item(item)

        self.assertEqual(db.checklist_state(checklist, schedule), [])
        archived = db.checklist_state(checklist, schedule, include_archived=True)
        self.assertEqual(archived[0]['status'], 'ok')
        self.assertEqual(archived[0]['archived'], 1)
        with db.conn() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM checklist_marks").fetchone()[0], 1)

    def test_dates_include_recent_past_and_near_future(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        person = db.add_person_by_tg_id(self.team, 42)
        today = date_cls.today()
        for delta in (-2, 2, 70):
            schedule = db.create_schedule(
                self.team, (today + timedelta(days=delta)).isoformat()
            )
            db.put_assignment(schedule, self.role, 0, person, 'confirmed')

        dates = [
            d['date'] for d in checklists.checklist_dates(db.get_checklist(checklist))
        ]
        self.assertIn((today - timedelta(days=2)).isoformat(), dates)
        self.assertIn((today + timedelta(days=2)).isoformat(), dates)
        self.assertNotIn((today + timedelta(days=70)).isoformat(), dates)
        self.assertLess(dates[0], today.isoformat())

    def test_pick_date_prefers_today_or_future(self):
        today = date_cls.today()
        self.assertEqual(checklists.pick_checklist_date([
            {'date': (today - timedelta(days=1)).isoformat()},
            {'date': (today + timedelta(days=1)).isoformat()},
        ]), (today + timedelta(days=1)).isoformat())

    def test_text_lists_who_marked(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Пункт')
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.add_person_by_tg_id(self.team, 42)
        db.set_checklist_mark(item, schedule, 'ok', 42)

        text = checklists.checklist_text(
            db.get_checklist(checklist), '2026-12-06',
            db.checklist_state(checklist, schedule), False, True,
        )
        self.assertIn('Отметили: id 42 — 1', text)

    def test_bulk_item_lines_are_split(self):
        self.assertEqual(
            checklists.parse_checklist_items(' Камера \n\n Батареи\nФокус '),
            ['Камера', 'Батареи', 'Фокус'],
        )
        many = '\n'.join(str(n) for n in range(80))
        self.assertEqual(len(checklists.parse_checklist_items(many)), 50)

    def test_items_move_and_stop_at_edges(self):
        checklist = db.add_checklist(self.team, self.role, 'Порядок')
        first = db.add_checklist_item(checklist, 'Первый')
        second = db.add_checklist_item(checklist, 'Второй')
        third = db.add_checklist_item(checklist, 'Третий')

        self.assertTrue(db.move_checklist_item(third, -1))
        self.assertEqual(
            [i['id'] for i in db.checklist_state(checklist, None)],
            [first, third, second],
        )
        self.assertFalse(db.move_checklist_item(first, -1))
        self.assertFalse(db.move_checklist_item(second, 1))

    def test_copy_keeps_items_but_not_rule_or_marks(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.add_checklist_item(checklist, 'Батареи')
        removed = db.add_checklist_item(checklist, 'Старый пункт')
        db.add_checklist_item(checklist, 'Фокус')
        db.delete_checklist_item(removed)
        db.set_checklist_time(checklist, '09:00')
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.set_checklist_mark(
            db.checklist_state(checklist, None)[0]['id'], schedule, 'ok', 42
        )

        new_id = db.copy_checklist(checklist, None)
        copied = db.get_checklist(new_id)

        self.assertIn('(копия)', copied['title'])
        self.assertIsNone(copied['role'])
        self.assertIsNone(copied['send_time'])
        self.assertIsNone(copied['send_before'])
        self.assertEqual(
            [i['text'] for i in db.checklist_state(new_id, None)],
            ['Батареи', 'Фокус'],
        )
        self.assertTrue(all(
            i['status'] is None for i in db.checklist_state(new_id, schedule)
        ))

    def test_long_checklist_is_paged(self):
        checklist = db.add_checklist(self.team, self.role, 'Длинный')
        for n in range(30):
            db.add_checklist_item(checklist, f'Пункт {n}')
        db.set_team_curator(self.team, 88)

        text, markup, _ = checklists.checklist_view(
            self.team, db.get_checklist(checklist), None, 88
        )
        self.assertIn('Проверено: 0/30', text)
        self.assertIn('1/2', str(markup))

        _, second, _ = checklists.checklist_view(
            self.team, db.get_checklist(checklist), None, 88, page=1
        )
        self.assertIn('2/2', str(second))

    def test_weekdays_default_and_limited(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        self.assertEqual(
            db.checklist_weekdays(db.get_checklist(checklist)), set(range(7))
        )
        db.set_checklist_weekdays(checklist, {0, 6})
        self.assertEqual(
            db.checklist_weekdays(db.get_checklist(checklist)), {0, 6}
        )
        db.set_checklist_weekdays(checklist, set(range(7)))
        self.assertEqual(
            db.checklist_weekdays(db.get_checklist(checklist)), set(range(7))
        )

    def test_mark_status_cycles_through_not_applicable(self):
        self.assertEqual(checklists.next_checklist_status(None), 'ok')
        self.assertEqual(checklists.next_checklist_status('ok'), 'issue')
        self.assertEqual(checklists.next_checklist_status('issue'), 'na')
        self.assertIsNone(checklists.next_checklist_status('na'))

    def test_not_applicable_closes_item_without_problem(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Пункт')
        schedule = db.create_schedule(self.team, '2026-12-06')
        db.add_person_by_tg_id(self.team, 42)
        db.set_checklist_mark(item, schedule, 'na', 42)

        text = checklists.checklist_text(
            db.get_checklist(checklist), '2026-12-06',
            db.checklist_state(checklist, schedule), False, True,
        )
        self.assertIn('➖ неприменимо: 1', text)
        self.assertNotIn('проблем: 1', text)

    def test_can_mark_on_date_blocks_past_for_assignee(self):
        person = db.add_person_by_tg_id(self.team, 42)
        yesterday = (date_cls.today() - timedelta(days=1)).isoformat()
        schedule = db.create_schedule(self.team, yesterday)
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')

        self.assertFalse(access.can_mark_on_date(
            self.team, self.role, schedule, 42, yesterday
        ))
        self.assertTrue(access.can_mark_on_date(
            self.team, self.role, schedule, 42, date_cls.today().isoformat()
        ))
        db.set_team_curator(self.team, 88)
        self.assertTrue(access.can_mark_on_date(
            self.team, self.role, schedule, 88, yesterday
        ))

    def test_archived_item_has_no_action_buttons_in_history(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Старый пункт')
        yesterday = (date_cls.today() - timedelta(days=1)).isoformat()
        schedule = db.create_schedule(self.team, yesterday)
        db.add_person_by_tg_id(self.team, 42)
        db.set_checklist_mark(item, schedule, 'ok', 42)
        db.delete_checklist_item(item)
        db.set_team_curator(self.team, 88)

        _, markup, _ = checklists.checklist_view(
            self.team, db.get_checklist(checklist), yesterday, 88
        )
        rendered = str(markup)
        self.assertIn('удалён', rendered)
        self.assertNotIn('itemedit:', rendered)
        self.assertNotIn('mark:', rendered)

    def test_card_has_management_actions_not_marks(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.add_checklist_item(checklist, 'Пункт')
        db.create_schedule(self.team, date_cls.today().isoformat())
        db.set_team_curator(self.team, 88)

        text, markup = checklists.checklist_card_view(
            self.team, db.get_checklist(checklist)
        )
        rendered = str(markup)
        self.assertIn('Пройти', rendered)
        self.assertIn('Пункты', rendered)
        self.assertIn('Отправка', rendered)
        self.assertIn('История', rendered)
        self.assertNotIn(':mark:', rendered)
        self.assertIn('Пунктов: 1', text)

    def test_items_screen_opens_edit_and_reorder(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.add_checklist_item(checklist, 'Первый')
        db.add_checklist_item(checklist, 'Второй')

        text, markup = checklists.checklist_items_view(
            self.team, db.get_checklist(checklist), None
        )
        rendered = str(markup)
        self.assertIn('itemedit:', rendered)
        self.assertIn('itemup:', rendered)
        self.assertIn('itemdown:', rendered)
        self.assertIn('itemdel:', rendered)
        self.assertNotIn(':mark:', rendered)
        self.assertIn('Пункты', text)

    def test_rule_screen_has_time_and_days(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        text, markup = checklists.checklist_rule_view(
            self.team, db.get_checklist(checklist), None
        )
        rendered = str(markup)
        self.assertIn('time_fixed:', rendered)
        self.assertIn('time_before:', rendered)
        self.assertIn('daytoggle:', rendered)
        self.assertIn('Дни:', text)

    def test_history_lists_dates_and_issues(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        item = db.add_checklist_item(checklist, 'Пункт')
        db.add_person_by_tg_id(self.team, 42)
        schedule = db.create_schedule(self.team, date_cls.today().isoformat())
        db.set_checklist_mark(item, schedule, 'issue', 42)

        text, markup = checklists.checklist_history_view(
            self.team, db.get_checklist(checklist)
        )
        self.assertIn('История', text)
        self.assertIn('⚠️ 1', text)
        self.assertIn(':show:', str(markup))

    def test_menu_entry_shows_partial_progress_and_quick_run(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        first = db.add_checklist_item(checklist, 'Первый')
        db.add_checklist_item(checklist, 'Второй')
        person = db.add_person_by_tg_id(self.team, 42)
        today = date_cls.today().isoformat()
        schedule = db.create_schedule(self.team, today)
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')
        db.set_checklist_mark(first, schedule, 'ok', 42)

        entries = checklists.checklist_menu_entries(
            self.team, db.checklists_for_team(self.team)
        )
        self.assertEqual(entries[0]['iso'], today)
        self.assertIn('1/2', entries[0]['label'])

    def test_run_screen_has_no_editor_actions(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.add_checklist_item(checklist, 'Пункт')
        db.create_schedule(self.team, date_cls.today().isoformat())
        db.set_team_curator(self.team, 88)

        text, markup, _ = checklists.checklist_view(
            self.team, db.get_checklist(checklist),
            date_cls.today().isoformat(), 88,
        )
        rendered = str(markup)
        self.assertIn(':mark:', rendered)
        self.assertIn('К карточке', rendered)
        self.assertNotIn('itemedit:', rendered)
        self.assertNotIn('time_fixed:', rendered)
        self.assertNotIn('Дни:', text)

    def test_assignee_run_screen_has_only_marks_and_back(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.add_checklist_item(checklist, 'Пункт')
        person = db.add_person_by_tg_id(self.team, 42)
        today = date_cls.today().isoformat()
        schedule = db.create_schedule(self.team, today)
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')
        aid = db.assignments_of(schedule)[0]['id']

        _, markup, _ = checklists.checklist_view(
            self.team, db.get_checklist(checklist), today, 42, aid
        )
        rendered = str(markup)
        self.assertIn(':mark:', rendered)
        self.assertIn(f'clr:{aid}', rendered)
        self.assertNotIn('card:', rendered)
        self.assertNotIn('itemedit:', rendered)

    def test_history_keeps_dates_with_sent_checklist(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        yesterday = (date_cls.today() - timedelta(days=1)).isoformat()
        schedule = db.create_schedule(self.team, yesterday)
        db.mark_checklist_sent(checklist, schedule, 42)

        dates = [
            d['date'] for d in checklists.checklist_dates(db.get_checklist(checklist))
        ]
        self.assertIn(yesterday, dates)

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
        text = checklists.checklist_text(db.get_checklist(checklist), None, [], False, True)
        self.assertIn('время начала не задано', text)

        db.set_service_start(self.team, 6, '10:00')
        text = checklists.checklist_text(db.get_checklist(checklist), None, [], False, True)
        self.assertIn('Вс в 09:00', text)

        # Дата без своего времени (понедельник) не должна прятать правило,
        # которое сработает в другие дни.
        text = checklists.checklist_text(db.get_checklist(checklist), '2026-11-23', [], False, True)
        self.assertIn('Вс в 09:00', text)

    def test_parse_clock(self):
        self.assertEqual(checklists.parse_clock('9:30'), '09:30')
        self.assertEqual(checklists.parse_clock('09.30'), '09:30')
        self.assertEqual(checklists.parse_clock('930'), '09:30')
        self.assertEqual(checklists.parse_clock('2330'), '23:30')
        self.assertIsNone(checklists.parse_clock('24:00'))
        self.assertIsNone(checklists.parse_clock('9:70'))
        self.assertIsNone(checklists.parse_clock('вечером'))

    def test_send_rule_fixed_and_before_service(self):
        checklist = db.add_checklist(self.team, self.role, 'Проверка')
        db.set_checklist_time(checklist, '09:30')
        self.assertEqual(
            checklists.checklist_rule(db.get_checklist(checklist), '10:00'),
            ('09:30', 'в 09:30'),
        )

        db.set_checklist_before(checklist, 60)
        due, label = checklists.checklist_rule(db.get_checklist(checklist), '10:00')
        self.assertEqual(due, '09:00')
        self.assertIn('за 60 мин', label)

        due, _ = checklists.checklist_rule(db.get_checklist(checklist), None)
        self.assertIsNone(due)

        db.set_checklist_before(checklist, 60)
        due, label = checklists.checklist_rule(db.get_checklist(checklist), '22:00')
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
        checklists._checklist_attempts.clear()
        checklists._checklist_control_attempts.clear()
        self.path_patch.stop()
        self.tmp.cleanup()

    @contextmanager
    def sending_now(self):
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenDateTime), \
                patch.object(app.bot, 'send_message', new=AsyncMock()) as send:
            yield send

    async def test_sends_once_at_due_time(self):
        db.set_checklist_time(self.checklist, '09:00')
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 1)
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], 42)
        self.assertIn('Открыть чек-лист', str(send.await_args.kwargs['reply_markup']))

    async def test_sends_by_minutes_before_service(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_before(self.checklist, 60)
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 1)
        send.assert_awaited_once()

    async def test_skips_when_rule_has_no_time_yet(self):
        self.assertEqual(await checklists.send_checklist_trackers(), 0)

    async def test_role_checklist_not_sent_to_person_on_other_role(self):
        other = db.add_role(self.team, '🎧', 'Звук', 1, 'Звук')
        db.put_assignment(self.schedule, self.role, 0, None, 'vacant')
        other_person = db.add_person_by_tg_id(self.team, 43)
        db.put_assignment(self.schedule, other, 0, other_person, 'confirmed')
        db.set_checklist_time(self.checklist, '09:00')
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    async def test_before_rule_is_not_sent_after_service_started(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '10:00')
        db.set_checklist_before(self.checklist, 60)
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenAfterService), \
                patch.object(app.bot, 'send_message', new=AsyncMock()) as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    async def test_failed_send_is_not_retried_after_restart(self):
        db.set_checklist_time(self.checklist, '09:00')
        db.mark_checklist_failed(self.checklist, self.schedule, 42)
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        send.assert_not_awaited()

    @contextmanager
    def control_at(self, frozen):
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', frozen), \
                patch('notifications.datetime', frozen), \
                patch.object(app.bot, 'send_message', new=AsyncMock()) as send, \
                patch.object(checklists, 'notify_team', new=AsyncMock()) as notify:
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
            self.assertEqual(await checklists.send_checklist_controls(), 1)
            self.assertEqual(await checklists.send_checklist_controls(), 0)
        send.assert_awaited_once()
        self.assertEqual(send.await_args.args[0], 42)
        self.assertIn('Не отмечено: 1 из 1', send.await_args.args[1])
        notify.assert_not_awaited()

    async def test_no_reminder_when_checklist_is_marked(self):
        self.prepare_control(marked='ok')
        with self.control_at(FrozenDateTime) as (send, notify):
            self.assertEqual(await checklists.send_checklist_controls(), 0)
        send.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_escalates_to_curator_before_service_start(self):
        self.prepare_control()
        with self.control_at(FrozenBeforeService) as (send, notify):
            self.assertEqual(await checklists.send_checklist_controls(), 2)
            self.assertEqual(await checklists.send_checklist_controls(), 0)
        send.assert_awaited_once()
        notify.assert_awaited_once()
        self.assertEqual(notify.await_args.kwargs['role'], self.role)
        self.assertIn('не отмечено 1 из 1', notify.await_args.args[1])

    async def test_escalation_reports_issue_even_when_all_items_marked(self):
        self.prepare_control(marked='issue')
        with self.control_at(FrozenBeforeService) as (send, notify):
            self.assertEqual(await checklists.send_checklist_controls(), 1)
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
            self.assertEqual(await checklists.send_checklist_controls(), 0)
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
            self.assertEqual(await checklists.send_checklist_controls(), 1)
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
            self.assertEqual(await checklists.send_checklist_controls(), 1)
        send.assert_not_awaited()
        notify.assert_awaited_once()

    async def test_failed_send_warns_curator_once(self):
        db.set_checklist_time(self.checklist, '09:00')
        failing = AsyncMock(side_effect=RuntimeError('blocked'))
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenDateTime), \
                patch.object(app.bot, 'send_message', new=failing), \
                patch.object(checklists, 'notify_team', new=AsyncMock(return_value=1)) as notify:
            for _ in range(checklists.MAX_CHECKLIST_ATTEMPTS):
                await checklists.send_checklist_trackers()
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        notify.assert_awaited_once()
        self.assertIn('не получил', notify.await_args.args[1])

    async def test_manual_send_reaches_assignees_and_marks_delivery(self):
        with patch.object(app.bot, 'send_message', new=AsyncMock()) as send:
            sent, failed = await checklists.send_checklist_now(
                self.team, db.get_checklist(self.checklist), self.today
            )
        self.assertEqual((sent, failed), (1, 0))
        send.assert_awaited_once()
        self.assertEqual(len(db.checklist_control_rows(self.today)), 1)

    async def test_manual_send_refuses_when_nobody_is_assigned(self):
        db.put_assignment(self.schedule, self.role, 0, None, 'vacant')
        with patch.object(app.bot, 'send_message', new=AsyncMock()) as send:
            sent, failed = await checklists.send_checklist_now(
                self.team, db.get_checklist(self.checklist), self.today
            )
        self.assertEqual((sent, failed), (0, 0))
        send.assert_not_awaited()

    async def test_first_issue_warns_curator(self):
        item_id = db.add_checklist_item(self.checklist, 'Батареи')
        item = db.get_checklist_item(item_id)
        checklist = db.get_checklist(self.checklist)
        with patch('checklists.sending_allowed', return_value=True), \
                patch.object(checklists, 'notify_team', new=AsyncMock(return_value=1)) as notify:
            self.assertTrue(await checklists.notify_checklist_issue(
                self.team, checklist, self.today, self.schedule, item, 42, 'Алиса', 1,
            ))
            self.assertFalse(await checklists.notify_checklist_issue(
                self.team, checklist, self.today, self.schedule, item, 42,
                'Алиса', 1, had_issues=True,
            ))
        notify.assert_awaited_once()
        self.assertIn('проблема', notify.await_args.args[1])

    async def test_issue_marked_by_curator_does_not_warn(self):
        item_id = db.add_checklist_item(self.checklist, 'Батареи')
        item = db.get_checklist_item(item_id)
        checklist = db.get_checklist(self.checklist)
        db.set_team_curator(self.team, 88)
        with patch('checklists.sending_allowed', return_value=True), \
                patch.object(checklists, 'notify_team', new=AsyncMock(return_value=1)) as notify:
            self.assertFalse(await checklists.notify_checklist_issue(
                self.team, checklist, self.today, self.schedule, item, 88, 'Куратор', 1,
            ))
        notify.assert_not_awaited()

    async def test_weekday_restriction_skips_send(self):
        db.set_checklist_time(self.checklist, '09:00')
        other_day = (date_cls.today().weekday() + 1) % 7
        db.set_checklist_weekdays(self.checklist, {other_day})
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 0)
        send.assert_not_awaited()

        db.set_checklist_weekdays(self.checklist, {date_cls.today().weekday()})
        with self.sending_now() as send:
            self.assertEqual(await checklists.send_checklist_trackers(), 1)
        send.assert_awaited_once()

    async def test_summary_after_service_is_sent_once(self):
        self.prepare_control()
        with self.control_at(FrozenAfterReport) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 1)
            self.assertEqual(await checklists.send_checklist_reports(), 0)
        send.assert_not_awaited()
        notify.assert_awaited_once()
        self.assertIn('Итог чек-листа', notify.await_args.args[1])

    async def test_no_summary_when_checklist_is_closed(self):
        self.prepare_control(marked='ok')
        with self.control_at(FrozenAfterReport) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 0)
            self.assertEqual(await checklists.send_checklist_reports(), 0)
        send.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_summary_waits_configured_delay(self):
        self.prepare_control()
        with self.control_at(FrozenAfterService) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 0)
        send.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_failed_notice_retried_when_curator_unreachable(self):
        db.set_checklist_time(self.checklist, '09:00')
        failing = AsyncMock(side_effect=RuntimeError('blocked'))
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenDateTime), \
                patch.object(app.bot, 'send_message', new=failing), \
                patch.object(checklists, 'notify_team', new=AsyncMock(return_value=0)):
            for _ in range(checklists.MAX_CHECKLIST_ATTEMPTS):
                await checklists.send_checklist_trackers()

        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenDateTime), \
                patch.object(checklists, 'notify_team', new=AsyncMock(return_value=1)) as notify:
            self.assertEqual(await checklists.notify_checklist_failures(), 1)
            self.assertEqual(await checklists.notify_checklist_failures(), 0)
        notify.assert_awaited_once()

    async def test_late_service_summary_is_sent_before_window_closes(self):
        db.set_service_start(self.team, date_cls.today().weekday(), '20:00')
        db.set_checklist_time(self.checklist, '09:00')
        db.mark_checklist_sent(
            self.checklist, self.schedule, 42,
            when=f'{date_cls.today().isoformat()}T08:00:00',
        )
        db.add_checklist_item(self.checklist, 'Батареи')
        with self.control_at(FrozenLateReport) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 1)
        send.assert_not_awaited()
        notify.assert_awaited_once()

    async def test_yesterday_late_summary_is_sent_next_morning(self):
        yesterday = date_cls.today() - timedelta(days=1)
        schedule = db.create_schedule(self.team, yesterday.isoformat())
        person = db.add_person_by_tg_id(self.team, 44)
        db.put_assignment(schedule, self.role, 0, person, 'confirmed')
        db.set_service_start(self.team, yesterday.weekday(), '21:30')
        db.set_checklist_time(self.checklist, '20:00')
        db.mark_checklist_sent(
            self.checklist, schedule, 44,
            when=f'{yesterday.isoformat()}T20:00:00',
        )
        db.add_checklist_item(self.checklist, 'Батареи')

        with self.control_at(FrozenDateTime) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 1)
            self.assertEqual(await checklists.send_checklist_reports(), 0)
        send.assert_not_awaited()
        notify.assert_awaited_once()

    async def test_summary_not_repeated_for_new_recipient(self):
        self.prepare_control()
        with self.control_at(FrozenAfterReport) as (send, notify):
            self.assertEqual(await checklists.send_checklist_reports(), 1)
            second = db.add_person_by_tg_id(self.team, 43)
            db.put_assignment(self.schedule, self.role, 1, second, 'confirmed')
            db.mark_checklist_sent(
                self.checklist, self.schedule, 43,
                when=f'{date_cls.today().isoformat()}T08:00:00',
            )
            self.assertEqual(await checklists.send_checklist_reports(), 0)
        send.assert_not_awaited()
        notify.assert_awaited_once()

    async def test_reminder_attempts_are_capped(self):
        self.prepare_control()
        failing = AsyncMock(side_effect=RuntimeError('blocked'))
        with patch('checklists.sending_allowed', return_value=True), \
                patch('checklists.datetime', FrozenDateTime), \
                patch.object(app.bot, 'send_message', new=failing), \
                patch.object(checklists, 'notify_team', new=AsyncMock()):
            for _ in range(checklists.MAX_CHECKLIST_ATTEMPTS):
                await checklists.send_checklist_controls()
            self.assertEqual(await checklists.send_checklist_controls(), 0)
        self.assertEqual(failing.await_count, checklists.MAX_CHECKLIST_ATTEMPTS)


if __name__ == '__main__':
    unittest.main()
