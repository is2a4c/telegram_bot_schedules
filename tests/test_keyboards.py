import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import db
import keyboards


def callbacks(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def button_texts(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        db.set_setting(self.team, 'service_days', '2,6')
        self.sound = db.add_role(
            self.team, '🎧', 'Звук', 2, plural='Звуки', key='sound'
        )
        self.text_role = db.add_role(
            self.team, '🎸', 'Группа', 1, key='band'
        )
        self.a = db.add_person(self.team, 'Аня', 'anya', [('sound', 'responsible')])
        self.b = db.add_person(self.team, 'Борис', None, [('sound', 'responsible')])
        db.set_active(self.b, False)
        self.iso = '2026-12-06'
        self.sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(self.sid, 'sound', 0, self.a, 'confirmed')
        db.put_assignment(self.sid, 'sound', 1, None, 'vacant')
        db.put_assignment(self.sid, 'band', 0, None, 'vacant')

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def _checklist(self):
        cid = db.add_checklist(self.team, self.sound, 'Проверка')
        item = db.add_checklist_item(cid, 'Батареи')
        db.add_checklist_item(cid, 'Фокус')
        return cid, item

    def test_every_callback_fits_telegram_limit(self):
        cid, item = self._checklist()
        checklist = db.get_checklist(cid)
        items = [
            {'id': item, 'text': 'Батареи', 'status': 'ok', 'archived': 0},
            {'id': item + 1, 'text': 'Фокус', 'status': None, 'archived': 0},
        ]
        entries = [
            {'id': c['id'], 'label': c['title'], 'iso': self.iso}
            for c in db.checklists_for_team(self.team)
        ]
        markups = [
            keyboards.roster(self.team),
            keyboards.person(self.a, self.team),
            keyboards.schedules_menu(self.team),
            keyboards.schedule_card(self.team, self.iso),
            keyboards.slots_menu(self.team, self.iso),
            keyboards.auto_menu(self.team),
            keyboards.roles_menu(self.team),
            keyboards.reservation_slots(self.team, self.iso),
            keyboards.checklists_menu(self.team, entries, True),
            keyboards.checklist_screen(
                self.team, checklist, self.iso, items, True, True,
                aid=1, page=1, pages=3,
            ),
            keyboards.checklist_card_screen(self.team, checklist, self.iso),
            keyboards.checklist_items_screen(
                self.team, checklist, self.iso, items, page=1, pages=2
            ),
            keyboards.checklist_rule_screen(
                self.team, checklist, self.iso, {1, 3}, True
            ),
            keyboards.checklist_history_screen(
                self.team, checklist, [(self.iso, '06.12 · 1/2')]
            ),
            keyboards.person_checklists([(1, self.iso, 'Проверка')]),
            keyboards.assignment_checklist_menu(
                1, db.checklists_for_team(self.team), self.team, self.iso
            ),
        ]
        for markup in markups:
            for data in callbacks(markup):
                self.assertTrue(data)
                self.assertLessEqual(
                    len(data.encode()), 64, f'callback_data слишком длинный: {data}'
                )

    def test_long_role_key_callbacks_fit_telegram_limit(self):
        long_key = 'a' * 24
        db.add_role(self.team, '📹', 'Длинная роль', 12, key=long_key)
        candidate = {'id': 9999999999, 'name': 'Кандидат', 'username': None}
        markups = [
            keyboards.schedule_card(self.team, self.iso),
            keyboards.slots_menu(self.team, self.iso),
            keyboards.candidates_menu(self.iso, long_key, 'responsible', 11, [candidate], 999999),
            keyboards.trainee_candidates_menu(self.iso, long_key, [candidate], 999999),
            keyboards.reservation_candidates(self.team, self.iso, long_key, 11, [candidate]),
        ]
        for markup in markups:
            for data in callbacks(markup):
                self.assertLessEqual(len(data.encode()), 64, data)

    def test_roster_marks_inactive_and_hides_team_actions(self):
        markup = keyboards.roster(self.team)
        texts = button_texts(markup)
        self.assertTrue(any('🚫 Борис' in t for t in texts))
        self.assertIn('➕ Добавить человека', texts)
        self.assertIn('🔄 Подтянуть имена', texts)

        curator_view = keyboards.roster(self.team, full=False)
        self.assertNotIn('🔄 Подтянуть имена', button_texts(curator_view))

    def test_person_marks_responsible_and_trainee_skills(self):
        texts = button_texts(keyboards.person(self.a, self.team))
        self.assertTrue(any('Звук: ✅ ответственный' in t for t in texts))
        self.assertTrue(any('Группа: —' in t for t in texts))

        db.set_skill(self.b, 'sound', 'trainee')
        texts_b = button_texts(keyboards.person(self.b, self.team))
        self.assertTrue(any('Звук: 🌱 стажёр' in t for t in texts_b))
        self.assertTrue(any('✅ Включить' in t for t in texts_b))

    def test_person_limited_to_role_curator_scope(self):
        markup = keyboards.person(self.a, self.team, roles={'sound'})
        texts = button_texts(markup)
        self.assertFalse(any('Группа' in t for t in texts))
        self.assertNotIn('✏️ Переименовать', texts)
        self.assertNotIn('🗑 Удалить', texts)

    def test_schedule_card_by_status(self):
        draft = db.get_schedule(self.team, self.iso)
        db.set_schedule_status(draft['id'], 'draft')
        texts = button_texts(keyboards.schedule_card(self.team, self.iso))
        self.assertIn('🔄 Пересобрать', texts)
        self.assertIn('📨 Спросить всех', texts)
        self.assertIn('📤 Опубликовать', texts)

        db.set_schedule_status(draft['id'], 'reserved')
        texts = button_texts(keyboards.schedule_card(self.team, self.iso))
        self.assertIn('🎲 Собрать расписание', texts)
        self.assertIn('🗑 Удалить', texts)

    def test_schedule_card_without_schedule_offers_build(self):
        texts = button_texts(keyboards.schedule_card(self.team, '2026-12-13'))
        self.assertEqual(texts.count('🎲 Собрать расписание'), 1)

    def test_slots_menu_shows_people_and_trainee_action(self):
        texts = button_texts(keyboards.slots_menu(self.team, self.iso))
        self.assertTrue(any('Группа: — пусто —' in t for t in texts))
        self.assertTrue(any('Звук: Аня' in t for t in texts))
        self.assertTrue(any('Звук: — пусто —' in t for t in texts))
        self.assertIn('➕ Стажёр', texts)

    def test_service_days_menu_marks_selected_days(self):
        texts = button_texts(keyboards.days_menu(self.team))
        self.assertIn('✅ Ср', texts)
        self.assertIn('✅ Вс', texts)
        self.assertIn('Пн', texts)

    def test_auto_menu_shows_current_settings(self):
        db.set_setting(self.team, 'auto_enabled', '1')
        db.set_setting(self.team, 'publish_chat_title', 'Канал')
        texts = button_texts(keyboards.auto_menu(self.team))
        self.assertIn('🤖 Автопилот: ВКЛ ✅', texts)
        self.assertTrue(any('Ср, Вс' in t for t in texts))
        self.assertTrue(any('📢 Чат: Канал' in t for t in texts))

    def test_checklist_screen_marks_items_and_archived(self):
        cid, item = self._checklist()
        checklist = db.get_checklist(cid)
        items = [
            {'id': item, 'text': 'Батареи', 'status': 'ok', 'archived': 0},
            {'id': item + 1, 'text': 'Устаревший', 'status': None, 'archived': 1},
        ]
        markup = keyboards.checklist_screen(
            self.team, checklist, self.iso, items,
            can_mark=False, can_edit=False,
        )
        texts = button_texts(markup)
        self.assertIn('✅ Батареи', texts)
        self.assertIn('⬜ Устаревший · удалён', texts)
        self.assertNotIn('➕ Пункт', texts)
        self.assertFalse(any('itemedit:' in (d or '') for d in callbacks(markup)))

    def test_checklist_screen_navigation_and_card_link(self):
        cid, item = self._checklist()
        checklist = db.get_checklist(cid)
        items = [{'id': item, 'text': 'Батареи', 'status': 'issue', 'archived': 0}]
        markup = keyboards.checklist_screen(
            self.team, checklist, self.iso, items,
            can_mark=True, can_edit=True, page=1, pages=3,
        )
        texts = button_texts(markup)
        self.assertIn('⬅️', texts)
        self.assertIn('➡️', texts)
        self.assertIn('2/3', texts)
        self.assertIn('⚙️ К карточке', texts)
        self.assertNotIn('🗑 Удалить чек-лист', texts)
        self.assertNotIn('06.12', texts)
        self.assertTrue(any('card:' in (d or '') for d in callbacks(markup)))

    def test_checklist_rule_screen_hides_every_day_when_all_selected(self):
        cid, _ = self._checklist()
        checklist = db.get_checklist(cid)
        texts = button_texts(
            keyboards.checklist_rule_screen(
                self.team, checklist, None, set(range(7)), True
            )
        )
        self.assertNotIn('Каждый день', texts)
        self.assertIn('🚫 Не присылать', texts)
        self.assertIn('✅Пн', texts)
        self.assertIn('🕘 В конкретное время', texts)

    def test_checklist_items_screen_has_edit_and_order_controls(self):
        cid, item = self._checklist()
        checklist = db.get_checklist(cid)
        items = [{'id': item, 'text': 'Батареи', 'status': 'ok', 'archived': 0}]
        markup = keyboards.checklist_items_screen(
            self.team, checklist, self.iso, items
        )
        texts = button_texts(markup)
        self.assertTrue(any('✏️ Батареи' in t for t in texts))
        self.assertIn('↑', texts)
        self.assertIn('↓', texts)
        self.assertIn('🗑', texts)
        self.assertIn('➕ Добавить пункты', texts)

    def test_checklist_card_offers_execution_and_management(self):
        cid, _ = self._checklist()
        checklist = db.get_checklist(cid)
        texts = button_texts(
            keyboards.checklist_card_screen(self.team, checklist, self.iso)
        )
        self.assertTrue(any('Пройти' in t for t in texts))
        self.assertIn('✏️ Пункты', texts)
        self.assertIn('⏰ Отправка', texts)
        self.assertIn('📅 История', texts)

    def test_teams_menu_shows_role_flags(self):
        db.set_team_curator(self.team, 42)
        teams = db.all_teams()
        texts = button_texts(keyboards.teams_menu(teams, True, True))
        self.assertTrue(any('👤' in t for t in texts))
        self.assertIn('📢 Публикации', texts)
        self.assertIn('➕ Создать команду', texts)

    def test_service_time_menu_marks_days_and_clear_button(self):
        db.set_service_start(self.team, 2, '18:30')
        markup = keyboards.service_time_menu(
            self.team, db.service_start_times(self.team), db.service_days(self.team)
        )
        texts = button_texts(markup)
        self.assertIn('• Ср · 18:30', texts)
        self.assertIn('  Пн · —', texts)
        self.assertIn('🗑 Убрать все дни', texts)


if __name__ == '__main__':
    unittest.main()
