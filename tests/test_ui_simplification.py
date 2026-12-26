"""Регрессионные тесты упрощённого UI, изоляции main/cleaning и безопасных переходов."""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import config
import db
import keyboards as kb
import scheduler
from handlers import autopilot as autopilot_handler
from handlers import common as common_handler
from handlers import people as people_handler
from handlers import schedules as schedules_handler
from handlers import teams as teams_handler
from fakes import FakeCallback, FakeMessage, FakeState


def rows(markup):
    return markup.inline_keyboard


def flat_buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def datas(markup):
    return [b.callback_data for b in flat_buttons(markup) if b.callback_data]


def texts(markup):
    return [b.text for b in flat_buttons(markup)]


def last_markup(cb):
    call = cb.message.edit_text.await_args
    return call.kwargs.get('reply_markup') or (call.args[1] if len(call.args) > 1 else None)


class UiSimplificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда А')
        db.set_team_curator(self.team, 900)
        self.other_team = db.create_team('Команда Б')
        db.set_team_curator(self.other_team, 901)
        self.sound = db.add_role(self.team, '🎧', 'Звук', 2, key='sound')
        self.words = db.add_role(self.team, '🎤', 'Слово', 1, key='words')
        self.p1 = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.p2 = db.add_person(self.team, 'Боря', 'borya', [(self.sound, 'responsible')])
        self.p3 = db.add_person(self.team, 'Вера', 'vera', [(self.sound, 'trainee')])
        self.iso = (date.today() + timedelta(days=4)).isoformat()
        self.old_admins = config.ADMINS
        config.ADMINS = (900,)
        self.net_patches = [
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=555))),
            patch.object(app.bot, 'edit_message_text', new=AsyncMock()),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(schedules_handler, 'ask_everyone', new=AsyncMock(return_value=1)),
            patch.object(schedules_handler, 'sync_published_schedule', new=AsyncMock(return_value=True)),
            patch.object(schedules_handler, 'sync_service_sheet', new=AsyncMock(return_value=True)),
            patch.object(schedules_handler, 'ask_person', new=AsyncMock(return_value=True)),
            patch.object(schedules_handler, 'close_person_poll', new=AsyncMock()),
            patch.object(schedules_handler, 'close_role_polls_if_staffed', new=AsyncMock()),
            patch.object(schedules_handler, 'clear_displaced_questions', new=AsyncMock()),
            patch.object(autopilot_handler.auto, 'create_due_schedules', new=AsyncMock(return_value=[])),
            patch.object(autopilot_handler.auto, 'publish_due', new=AsyncMock(return_value=[])),
        ]
        for p in self.net_patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.net_patches:
            p.stop()
        config.ADMINS = self.old_admins
        common_handler.clear_pending_for_user(900)
        common_handler.PENDING_GROUP_LINK.clear()
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_live_keyboards_have_no_combine_sync_or_hours_and_all_backs_explicit(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.p1, 'pending')
        db.put_assignment(sid, self.sound, 1, self.p2, 'vacant')
        markups = [
            kb.roster(self.team, is_superadmin=True),
            kb.person(self.p1, self.team, can_manage_team=True, is_superadmin=True),
            kb.roles_menu(self.team),
            kb.auto_menu(self.team),
            kb.team_settings_menu(self.team, True),
            kb.schedule_card(self.team, self.iso),
            kb.schedule_card(self.team, self.iso, service_kind='cleaning'),
            kb.slots_menu(self.team, self.iso),
            kb.slots_menu(self.team, self.iso, service_kind='cleaning'),
            kb.role_curators_menu(self.team),
            kb.days_menu(self.team),
            kb.service_time_menu(self.team, {}, []),
        ]
        for m in markups:
            for d in datas(m):
                self.assertLessEqual(len(d.encode()), 64, d)
                self.assertNotIn('role_combine', d)
                self.assertNotIn('hours', d)
                self.assertNotEqual(d, 'sync')
            self.assertFalse(any('Совмещаем' in t for t in texts(m)))
            last_back = m.inline_keyboard[-1][0]
            self.assertEqual(last_back.text, '⬅️ Назад')
            self.assertNotIn(last_back.callback_data, ('sched', 'auto', 'list'))
            if m in (markups[7], markups[8]):
                self.assertTrue(last_back.callback_data.startswith(f'sc:{self.iso}'), last_back.callback_data)
            else:
                self.assertTrue(last_back.callback_data.startswith(f'tm:{self.team}'), last_back.callback_data)

        settings_sub = [
            kb.days_menu(self.team),
            kb.choice_menu('lead', [1, 3], 3, 'дн.', team_id=self.team),
            kb.service_time_menu(self.team, {}, []),
        ]
        for m in settings_sub:
            self.assertEqual(m.inline_keyboard[-1][0].callback_data, f'tm:{self.team}:cat:settings')

    def test_schedule_card_switch_and_back_no_self_loop(self):
        main_card = kb.schedule_card(self.team, self.iso)
        clean_card = kb.schedule_card(self.team, self.iso, service_kind='cleaning')
        self.assertIn('📅 Основное', texts(main_card))
        self.assertIn('🧹 Уборка', texts(main_card))
        self.assertIn(f'sc:{self.iso}:{self.team}:main', datas(main_card))
        self.assertIn(f'sc:{self.iso}:{self.team}:cleaning', datas(main_card))
        for m in (main_card, clean_card):
            self.assertEqual(m.inline_keyboard[-1][0].callback_data, f'tm:{self.team}')

        clean_buttons = flat_buttons(clean_card)
        clean_datas = [b.callback_data for b in clean_buttons]
        self.assertFalse(any((d or '').startswith('ta:') for d in clean_datas))
        self.assertFalse(any((d or '').startswith('brm:') for d in clean_datas))
        for d in clean_datas:
            if d.startswith(f'sc:{self.iso}'):
                continue
            self.assertTrue(d.endswith(f':{self.team}:cleaning') or d == f'tm:{self.team}', d)

    def test_card_text_minimal_and_vacant_trainees_hidden_everywhere(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.p1, 'confirmed')
        db.put_assignment(sid, self.sound, 1, None, 'vacant')
        db.put_assignment(sid, self.words, 0, self.p2, 'pending')
        db.put_assignment(sid, self.sound, 0, None, 'vacant', kind='trainee')
        db.put_assignment(sid, self.words, 1, self.p3, 'pending', kind='trainee')

        text = schedules_handler.card_text(self.team, self.iso)
        self.assertEqual(text.count('<b>'), 1)
        self.assertEqual(text.count('</b>'), 1)
        for forbidden in ('Статус:', '✅ подтвердил ·', 'Люди без лички', 'Могу участвовать', 'личку'):
            self.assertNotIn(forbidden, text)
        self.assertNotIn('↳', text.replace('Вера', ''))
        lines = [line for line in text.splitlines() if 'Вера' in line]
        self.assertEqual(len(lines), 1, text)
        self.assertIn('пусто: 1', text)

        clean_sid = db.create_schedule(self.team, self.iso, kind='cleaning')
        db.put_assignment(clean_sid, 'cleaning', 0, self.p1, 'confirmed', kind='responsible')
        clean_text = schedules_handler.card_text(self.team, self.iso, service_kind='cleaning')
        self.assertEqual(clean_text.count('<b>'), 1)
        self.assertIn('Аня', clean_text)
        self.assertNotIn('Звук', clean_text)

        slots = kb.slots_menu(self.team, self.iso)
        slot_texts = texts(slots)
        self.assertFalse(any('— пусто —' in t and 'стажёр' in t for t in slot_texts))
        self.assertFalse(any('стажёр' in t and 'Вера' not in t for t in slot_texts))
        self.assertEqual(sum(1 for d in datas(slots) if ':t:' in d), 1)

    def test_slots_menu_shows_all_configured_slots_without_rows_and_cleaning_two_slots(self):
        role = db.add_role(self.team, '📹', 'Камера', 3, key='cam')
        db.update_role(self.team, role, slots=3)
        sid = db.create_schedule(self.team, self.iso)
        self.assertEqual(db.assignments_of(sid), [])
        main_slots = kb.slots_menu(self.team, self.iso)
        cam_buttons = [d for d in datas(main_slots) if ':cam:' in (d or '') and d.startswith('cs:')]
        self.assertEqual(len(cam_buttons), 3)

        clean_sid = db.create_schedule(self.team, self.iso, kind='cleaning')
        db.put_assignment(clean_sid, 'cleaning', 0, self.p1, 'pending', kind='responsible')
        clean_slots = kb.slots_menu(self.team, self.iso, service_kind='cleaning')
        cs = [d for d in datas(clean_slots) if (d or '').startswith('cs:')]
        self.assertEqual(len(cs), 2, cs)
        self.assertTrue(all(d.endswith(f':{self.team}:cleaning') for d in cs), cs)
        self.assertFalse(any(d.startswith('ta:') for d in datas(clean_slots)))
        self.assertEqual(clean_slots.inline_keyboard[-1][0].callback_data, f'sc:{self.iso}:{self.team}:cleaning')

    def test_candidates_menu_confirm_exclude_current_and_clear_rules(self):
        sid = db.create_schedule(self.team, self.iso)
        row_id = db.place_person(sid, self.sound, 0, self.p1, 'pending')['id']
        current_row = db.get_assignment(row_id)
        candidates = [(db.get_person(self.p1), ''), (db.get_person(self.p2), '')]

        m = kb.candidates_menu(self.iso, self.sound, 'responsible', 0, candidates, self.team, current_assignment_id=row_id)
        t = texts(m)
        self.assertIn('✅ Подтвердить Аня', t)
        self.assertIn('🚫 Снять человека', t)
        self.assertNotIn('🕳 Оставить пустым', t)
        cp_buttons = [d for d in datas(m) if d.startswith('cp:')]
        self.assertFalse(any(f':{self.p1}:{self.team}' in d for d in cp_buttons))
        self.assertTrue(any(f':{self.p2}:{self.team}' in d for d in cp_buttons))
        self.assertTrue(any(f'cok:{row_id}:{self.team}' == d for d in datas(m)))
        self.assertIsNotNone(current_row)

        db.set_assignment_status(row_id, 'confirmed')
        m_conf = kb.candidates_menu(self.iso, self.sound, 'responsible', 0, candidates, self.team, current_assignment_id=row_id)
        self.assertFalse(any(x.startswith('✅ Подтвердить') for x in texts(m_conf)))
        self.assertIn('🚫 Снять человека', texts(m_conf))
        self.assertFalse(any(f':{self.p1}:{self.team}' in d for d in datas(m_conf) if d.startswith('cp:')))

        vacant_m = kb.candidates_menu(self.iso, self.sound, 'responsible', 1, candidates, self.team, current_assignment_id=None)
        self.assertFalse(any(':0:' in d and d.startswith('cp:') for d in datas(vacant_m)))
        self.assertFalse(any('Оставить пустым' in x or 'Снять человека' in x for x in texts(vacant_m)))

    async def test_replace_menu_handler_and_same_person_status_and_answer_order(self):
        sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(sid, 'polling')
        row = db.place_person(sid, self.sound, 0, self.p1, 'pending')
        events = []

        cb = FakeCallback(900, f'cs:{self.iso}:{self.sound}:r:0:{self.team}')
        cb.message.edit_text = AsyncMock(side_effect=lambda *a, **kw: events.append('edit'))

        async def track_answer(text=None, show_alert=False, **kw):
            events.append('answer')

        cb.answer = track_answer
        with patch.object(schedules_handler.scheduler, 'manual_candidates', return_value=[(db.get_person(self.p1), ''), (db.get_person(self.p2), '')]):
            await schedules_handler.cb_change_slot(cb, FakeState({'team_id': self.team}))
        self.assertEqual(events[0], 'answer', events)
        self.assertEqual(events.count('answer'), 1)
        menu = last_markup(cb)
        self.assertIn('✅ Подтвердить Аня', texts(menu))
        self.assertIn('🚫 Снять человека', texts(menu))

        db.set_assignment_status(row['id'], 'confirmed')
        same_cb = FakeCallback(900, f'cp:{self.iso}:{self.sound}:r:0:{self.p1}:{self.team}')
        edit_called = []

        async def fake_answer(text=None, show_alert=False, **kw):
            events.append('same_answer')

        same_cb.answer = fake_answer
        same_cb.message.edit_text = AsyncMock(side_effect=lambda *a, **kw: edit_called.append(1))
        with patch.object(schedules_handler, 'ask_person', new=AsyncMock()) as ask_mock, \
                patch.object(schedules_handler, 'sync_published_schedule', new=AsyncMock()) as sync_mock:
            order = []

            async def ans2(*a, **kw):
                order.append('answer')

            async def net(*a, **kw):
                order.append('net')

            same_cb.answer = ans2
            sync_mock.side_effect = net
            await schedules_handler.apply_change_person(same_cb, FakeState({'team_id': self.team}))
        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertEqual(order[0], 'answer', order)
        self.assertEqual(same_cb.message.answers if hasattr(same_cb.message, 'answers') else [], [])
        self.assertEqual(len(edit_called), 1)
        ask_mock.assert_not_awaited()

    async def test_same_person_pending_preserves_pending_status(self):
        sid = db.create_schedule(self.team, self.iso)
        row = db.place_person(sid, self.sound, 0, self.p1, 'pending')
        cb = FakeCallback(900, f'cp:{self.iso}:{self.sound}:r:0:{self.p1}:{self.team}')
        with patch.object(schedules_handler, 'ask_person', new=AsyncMock()) as ask_mock:
            await schedules_handler.apply_change_person(cb, FakeState({'team_id': self.team}))
        self.assertEqual(db.get_assignment(row['id'])['status'], 'pending')
        self.assertEqual(cb.answers[-1][1], False)
        ask_mock.assert_not_awaited()

    async def test_back_handlers_cross_team_and_person_fsm_sync(self):
        person_b = db.add_person(self.other_team, 'Чужой', None, [])
        state = FakeState({'team_id': self.team})
        cb = FakeCallback(901, f'pp:{person_b}')
        # 901 управляет только командой Б — FSM про А должен быть заменён на Б
        await people_handler.cb_person(cb, state)
        self.assertEqual(state.data.get('team_id'), self.other_team)
        back_cb = last_markup(cb).inline_keyboard[-1][0].callback_data
        self.assertEqual(back_cb, f'tm:{self.other_team}:cat:team')

        state_a = FakeState({'team_id': self.team})
        roster_cb = FakeCallback(901, back_cb)
        await teams_handler.cb_team(roster_cb, state_a)
        self.assertEqual(state_a.data.get('team_id'), self.other_team)
        self.assertIn('Чужой', ' '.join(texts(last_markup(roster_cb))))

        db.set_team_curator(self.team, 555)
        db.set_team_curator(self.other_team, 777)
        foreign_card = FakeCallback(555, f'sc:{self.iso}:{self.other_team}')
        await schedules_handler.cb_card(foreign_card, FakeState({'team_id': self.team}))
        self.assertTrue(foreign_card.answers[-1][1])
        self.assertEqual(foreign_card.message.edit_text.await_count, 0)

    async def test_cleaning_actions_isolated_from_main_and_old_callbacks_default_main(self):
        main_sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(main_sid, self.sound, 0, self.p1, 'confirmed')
        clean_sid = db.create_schedule(self.team, self.iso, kind='cleaning')
        db.put_assignment(clean_sid, 'cleaning', 0, self.p2, 'pending', kind='responsible')

        card_cb = FakeCallback(900, f'sc:{self.iso}:{self.team}:cleaning')
        await schedules_handler.cb_card(card_cb, FakeState({'team_id': self.team}))
        self.assertIn('🧹', card_cb.message.edit_text.await_args.args[0])

        with patch.object(schedules_handler.scheduler, 'build_draft', wraps=scheduler.build_draft) as build_spy:
            mk_cb = FakeCallback(900, f'mk:{self.iso}:{self.team}:cleaning')
            await schedules_handler.cb_make(mk_cb, FakeState({'team_id': self.team}))
            self.assertEqual(build_spy.call_args.kwargs.get('kind'), 'cleaning')
        self.assertEqual(mk_cb.answers[-1][1], False)
        self.assertEqual(len(mk_cb.answers), 1)
        self.assertEqual(mk_cb.message.answers, [])
        self.assertEqual(len(db.assignments_of(clean_sid)), 2)
        main_rows = db.assignments_of(main_sid)
        self.assertEqual(len(main_rows), 1)
        self.assertEqual(main_rows[0]['person_id'], self.p1)

        with patch.object(schedules_handler, 'publish_schedule', new=AsyncMock(return_value=True)) as pub_mock:
            pb_clean = FakeCallback(900, f'pb:{self.iso}:{self.team}:cleaning')
            await schedules_handler.cb_publish(pb_clean, FakeState({'team_id': self.team}))
            self.assertEqual(pub_mock.await_args.args[0], clean_sid)

            pb_main_old = FakeCallback(900, f'pb:{self.iso}:{self.team}')
            await schedules_handler.cb_publish(pb_main_old, FakeState({'team_id': self.team}))
            self.assertEqual(pub_mock.await_args.args[0], main_sid)

        sh_clean = FakeCallback(900, f'sh:{self.iso}:{self.team}:cleaning')
        await schedules_handler.cb_sheet(sh_clean, FakeState({'team_id': self.team}))
        clean_after_sheet = db.get_schedule_by_id(clean_sid)
        self.assertIsNotNone(clean_after_sheet['sheet_message_id'])
        self.assertIsNone(db.get_schedule_by_id(main_sid)['sheet_message_id'])
        sheet_markup = app.bot.send_message.await_args.kwargs['reply_markup']
        self.assertTrue(any(f'sc:{self.iso}:{self.team}:cleaning' == d for d in datas(sheet_markup)))

        sd_cb = FakeCallback(900, f'sd:{self.iso}:{self.team}:cleaning')
        sd_state = FakeState({'team_id': self.team})
        await schedules_handler.cb_edit_description(sd_cb, sd_state)
        self.assertEqual(sd_state.data.get('service_kind'), 'cleaning')
        msg = FakeMessage(900, text='После кофе')
        await schedules_handler.on_schedule_description(msg, sd_state)
        self.assertEqual(db.get_schedule_by_id(clean_sid)['description'], 'После кофе')
        self.assertIsNone(db.get_schedule_by_id(main_sid)['description'])

        forged_cs = FakeCallback(900, f'cs:{self.iso}:{self.sound}:r:0:{self.team}:cleaning')
        await schedules_handler.cb_change_slot(forged_cs, FakeState({'team_id': self.team}))
        self.assertTrue(forged_cs.answers[-1][1])

        forged_cp = FakeCallback(900, f'cp:{self.iso}:{self.sound}:r:0:{self.p2}:{self.team}:cleaning')
        await schedules_handler.apply_change_person(forged_cp, FakeState({'team_id': self.team}))
        self.assertTrue(forged_cp.answers[-1][1])

        del_prompt = FakeCallback(900, f'dl:{self.iso}:{self.team}:cleaning')
        await schedules_handler.cb_delete(del_prompt, FakeState({'team_id': self.team}))
        confirm_data = datas(last_markup(del_prompt))[0]
        self.assertIn(f':{self.team}:', confirm_data)
        self.assertTrue(confirm_data.endswith(':cleaning'))
        del_yes = FakeCallback(900, confirm_data)
        await schedules_handler.cb_delete(del_yes, FakeState({'team_id': self.team}))
        self.assertIsNone(db.get_schedule(team_id=self.team, date=self.iso, kind='cleaning'))
        self.assertIsNotNone(db.get_schedule(self.team, self.iso, 'main'))
        self.assertEqual(last_markup(del_yes).inline_keyboard[-1][0].callback_data, f'tm:{self.team}')
        self.assertIn('🧹', del_yes.message.edit_text.await_args.args[0])
        self.assertEqual(del_yes.message.answers, [])

    async def test_cleaning_slot_replace_and_confirm_flow_stays_in_cleaning(self):
        main_sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(main_sid, self.sound, 0, self.p1, 'confirmed')
        clean_sid = db.create_schedule(self.team, self.iso, kind='cleaning')
        db.put_assignment(clean_sid, 'cleaning', 0, self.p2, 'pending', kind='responsible')

        cs_cb = FakeCallback(900, f'cs:{self.iso}:cleaning:r:0:{self.team}:cleaning')
        await schedules_handler.cb_change_slot(cs_cb, FakeState({'team_id': self.team}))
        menu = last_markup(cs_cb)
        self.assertIn('🚫 Снять человека', texts(menu))
        back_cb = menu.inline_keyboard[-1][0].callback_data
        self.assertEqual(back_cb, f'ch:{self.iso}:{self.team}:cleaning')
        cp_datas = [d for d in datas(menu) if d.startswith('cp:') and f':{self.p3}:' in d]
        self.assertEqual(len(cp_datas), 1)
        self.assertTrue(cp_datas[0].endswith(f':{self.team}:cleaning'))

        cp_cb = FakeCallback(900, cp_datas[0])
        await schedules_handler.apply_change_person(cp_cb, FakeState({'team_id': self.team}))
        clean_rows = db.assignments_of(clean_sid)
        slot0 = next(a for a in clean_rows if a['slot'] == 0)
        self.assertEqual(slot0['person_id'], self.p3)
        self.assertEqual(slot0['status'], 'pending')
        main_rows = db.assignments_of(main_sid)
        self.assertEqual(len(main_rows), 1)
        self.assertEqual(main_rows[0]['person_id'], self.p1)
        self.assertEqual(cp_cb.message.answers, [])
        self.assertEqual(len(cp_cb.answers), 1)

        cok_cb = FakeCallback(900, f'cok:{slot0["id"]}:{self.team}')
        with patch.object(schedules_handler, 'curator_confirm_assignment', new=AsyncMock(return_value=(True, 'ok'))) as confirm_mock:
            await schedules_handler.cb_curator_confirm(cok_cb, FakeState({'team_id': self.team}))
        confirm_mock.assert_awaited_once_with(slot0['id'])
        self.assertEqual(len(cok_cb.answers), 1)
        self.assertIn('🧹', cok_cb.message.edit_text.await_args.args[0])

    async def test_cleaning_change_shows_exactly_two_slots_via_handler(self):
        clean_sid = db.create_schedule(self.team, self.iso, kind='cleaning')
        cb = FakeCallback(900, f'ch:{self.iso}:{self.team}:cleaning')
        await schedules_handler.cb_change(cb, FakeState({'team_id': self.team}))
        markup = last_markup(cb)
        cs = [d for d in datas(markup) if (d or '').startswith('cs:')]
        self.assertEqual(len(cs), 2)
        self.assertFalse(any(d.startswith('ta:') for d in datas(markup)))
        self.assertEqual(markup.inline_keyboard[-1][0].callback_data, f'sc:{self.iso}:{self.team}:cleaning')
        self.assertIsNotNone(clean_sid)

    async def test_person_curator_controls_permissions_and_back(self):
        manager = 900
        superadmin = 42
        old_admins = config.ADMINS
        config.ADMINS = (superadmin,)
        try:
            with db.conn() as c:
                c.execute('UPDATE people SET tg_id = 12345 WHERE id = ?', (self.p1,))
            manager_kb = people_handler.person_kb(self.p1, self.team, manager)
            self.assertTrue(any((d or '').startswith('pc:r:') for d in datas(manager_kb)))
            self.assertFalse(any((d or '').startswith('pc:t:') for d in datas(manager_kb)))

            admin_kb = people_handler.person_kb(self.p1, self.team, superadmin)
            self.assertTrue(any((d or '').startswith('pc:t:') for d in datas(admin_kb)))

            sub_cb = FakeCallback(manager, f'pc:r:{self.team}:{self.p1}')
            await people_handler.cb_person_curator(sub_cb, FakeState({'team_id': self.team}))
            sub_markup = last_markup(sub_cb)
            self.assertTrue(any(f'pc:rt:{self.team}:{self.p1}:{self.sound}' == d for d in datas(sub_markup)))
            self.assertEqual(sub_markup.inline_keyboard[-1][0].callback_data, f'pp:{self.p1}')

            toggle_cb = FakeCallback(manager, f'pc:rt:{self.team}:{self.p1}:{self.sound}')
            await people_handler.cb_person_curator(toggle_cb, FakeState({'team_id': self.team}))
            self.assertEqual(db.curated_roles(self.team, 12345), {self.sound})
            self.assertTrue(toggle_cb.answers)

            tg_cb = FakeCallback(superadmin, f'pc:t:{self.team}:{self.p1}')
            await people_handler.cb_person_curator(tg_cb, FakeState({'team_id': self.team}))
            self.assertEqual(db.get_team(self.team)['curator_tg_id'], 12345)
            self.assertTrue(tg_cb.answers)

            db.set_team_curator(self.team, manager)
            denied_team_tg = FakeCallback(manager, f'pc:t:{self.team}:{self.p1}')
            await people_handler.cb_person_curator(denied_team_tg, FakeState({'team_id': self.team}))
            self.assertTrue(denied_team_tg.answers[-1][1])
            self.assertEqual(db.get_team(self.team)['curator_tg_id'], manager)
        finally:
            config.ADMINS = old_admins

    async def test_single_chat_ui_same_writer_relink_and_clear(self):
        settings = kb.team_settings_menu(self.team, True)
        settings_datas = datas(settings)
        self.assertIn('a:chat', settings_datas)
        self.assertNotIn(f'tm:{self.team}:group', settings_datas)
        self.assertFalse(any('rcur' in d or ':roles' in d or 'team_admin' in d for d in settings_datas))
        self.assertEqual(len([d for d in settings_datas if 'chat' in d or 'group' in d]), 1)

        with patch.object(autopilot_handler, 'ensure_bot_username', new=AsyncMock(return_value='my_bot')):
            cb_a = FakeCallback(900, 'a:chat')
            await autopilot_handler.cb_auto_set(cb_a, FakeState({'team_id': self.team}))
            cb_g = FakeCallback(900, f'tm:{self.team}:group')
            await teams_handler.cb_team(cb_g, FakeState({'team_id': self.team}))
            markup_a = last_markup(cb_a)
            markup_g = last_markup(cb_g)
            self.assertEqual(datas(markup_a), datas(markup_g))
            self.assertEqual(datas(markup_a)[-1], f'tm:{self.team}:cat:settings')
            self.assertEqual(common_handler.PENDING_GROUP_LINK[900], ('link', self.team))

        msg1 = FakeMessage(900, chat_type='supergroup', chat_id=-100700)
        msg1.chat.title = 'Чат 1'
        await common_handler.handle_group_start(msg1, SimpleNamespace(args=f'pub_{self.team}'))
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -100700)
        self.assertEqual(db.get_setting(self.team, 'publish_chat'), '-100700')

        common_handler.PENDING_GROUP_LINK[900] = ('link', self.team)
        msg2 = FakeMessage(900, chat_type='supergroup', chat_id=-100800)
        msg2.chat.title = 'Чат 2'
        await common_handler.handle_group_start(msg2, SimpleNamespace(args=f'link_{self.team}'))
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -100800)
        self.assertEqual(db.get_setting(self.team, 'publish_chat'), '-100800')
        self.assertEqual(db.get_team(self.team)['group_chat_title'], 'Чат 2')

        clear_cb = FakeCallback(900, 'a:chat:clear')
        await autopilot_handler.cb_auto_set(clear_cb, FakeState({'team_id': self.team}))
        self.assertIsNone(db.get_team(self.team)['group_chat_id'])
        self.assertFalse(db.get_setting(self.team, 'publish_chat'))

    async def test_unified_chat_link_supports_forum_topic(self):
        common_handler.PENDING_GROUP_LINK[900] = ('link', self.team)
        await common_handler._finish_group_pending(900, 'link', self.team, -100900, 'Форум', True)
        self.assertEqual(
            common_handler.PENDING_TOPIC_PICK[900], (self.team, -100900, 'Форум')
        )

    async def test_auto_text_concise_mentions_lead_for_both_without_hours(self):
        text = autopilot_handler.auto_text(self.team)
        self.assertNotIn('публиковать за', text.lower())
        self.assertIn('уборк', text.lower())

    def test_duplicate_decorators_removed(self):
        routers = (
            schedules_handler.router, teams_handler.router, autopilot_handler.router,
            common_handler.router, people_handler.router,
        )
        for router_obj in routers:
            for kind in ('callback_query', 'message'):
                seen = set()
                for h in getattr(router_obj, kind).handlers:
                    self.assertNotIn(h.callback, seen, f'дубль обработчика {h.callback.__name__}')
                    seen.add(h.callback)


if __name__ == '__main__':
    unittest.main()
