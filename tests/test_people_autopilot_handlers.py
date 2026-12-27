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
from handlers import autopilot as autopilot_handler
from handlers import people as people_handler
from handlers.common import PENDING_GROUP_LINK
from fakes import FakeCallback, FakeMessage, FakeState


class PeopleAndAutopilotHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.words = db.add_role(self.team, '🔠', 'Слова', 1, key='words')
        db.set_team_curator(self.team, 900)
        self.lead = db.add_person(self.team, 'Аня', 'anya', [('sound', 'responsible')])
        self.iso = (date.today() + timedelta(days=5)).isoformat()
        self.old_admins = config.ADMINS
        config.ADMINS = (900,)
        self.patches = [
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=10))),
            patch.object(app.bot, 'get_chat', new=AsyncMock(
                return_value=SimpleNamespace(first_name='Борис', username='boris', title=None)
            )),
            patch.object(autopilot_handler.auto, 'create_due_schedules', new=AsyncMock(return_value=[])),
            patch.object(autopilot_handler.auto, 'publish_due', new=AsyncMock(return_value=[])),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        config.ADMINS = self.old_admins
        PENDING_GROUP_LINK.clear()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_list_empty_and_populated_roster(self):
        empty_team = db.create_team('Пустая')
        db.set_team_curator(empty_team, 900)
        cb = FakeCallback(900, 'list')
        await people_handler.cb_list(cb, FakeState({'team_id': empty_team}))
        self.assertIn('Список пуст', cb.message.edit_text.await_args.args[0])

        cb = FakeCallback(900, 'list')
        await people_handler.cb_list(cb, FakeState({'team_id': self.team}))
        self.assertEqual(cb.message.edit_text.await_args.args[0], people_handler.ROSTER_TEXT)

    async def test_person_card_skill_cycle_and_trainee_switch(self):
        cb = FakeCallback(900, f'pp:{self.lead}')
        await people_handler.cb_person(cb, FakeState())
        self.assertIn('Аня', cb.message.edit_text.await_args.args[0])

        skill_cb = FakeCallback(900, f'sk:{self.lead}:{self.sound}')
        await people_handler.cb_skill(skill_cb)
        self.assertEqual(db.skill_level(self.lead, self.sound), 'trainee')
        self.assertIn('стажёр', skill_cb.answers[-1][0])

        db.set_skill(self.lead, self.words, 'responsible')
        db.add_person(self.team, 'Вера', None, [('words', 'trainee')])
        await people_handler.cb_skill(FakeCallback(900, f'sk:{self.lead}:{self.sound}'))

        limited = db.add_person(self.team, 'Лена', None, [('words', 'trainee')])
        switch_cb = FakeCallback(900, f'sk:{limited}:{self.sound}')
        await people_handler.cb_skill(switch_cb)
        await people_handler.cb_skill(switch_cb)
        self.assertFalse(switch_cb.answers[-1][1])
        self.assertEqual(db.skill_level(limited, self.sound), 'trainee')
        self.assertIsNone(db.skill_level(limited, self.words))

    async def test_skill_cycle_denied_for_foreign_role_curator(self):
        db.add_person_by_tg_id(self.team, 555)
        db.add_role_curator(self.team, self.words, 555)
        cb = FakeCallback(555, f'sk:{self.lead}:{self.sound}')
        await people_handler.cb_skill(cb)
        self.assertEqual(cb.answers, [('Это не твоя роль', True)])
        self.assertEqual(db.skill_level(self.lead, self.sound), 'responsible')

    async def test_toggle_active_and_legacy_sync_is_safe_without_fetch(self):
        cb = FakeCallback(900, f'tg:{self.lead}')
        await people_handler.cb_toggle_active(cb)
        self.assertEqual(db.get_person(self.lead)['active'], 0)
        self.assertIn('Убрал из расписания', cb.answers[-1][0])

        linked = db.add_person_by_tg_id(self.team, 700)
        app.bot.get_chat.reset_mock()
        sync_cb = FakeCallback(900, 'sync')
        await people_handler.cb_sync(sync_cb, FakeState({'team_id': self.team}))
        app.bot.get_chat.assert_not_awaited()
        self.assertIsNone(db.get_person(linked)['username'])
        self.assertTrue(sync_cb.answers)

        foreign_cb = FakeCallback(901, 'sync')
        await people_handler.cb_sync(foreign_cb, FakeState({'team_id': self.team}))
        app.bot.get_chat.assert_not_awaited()

    async def test_add_person_via_forward_username_and_duplicate(self):
        state = FakeState({'team_id': self.team})
        await people_handler.cb_add(FakeCallback(900, 'add'), state)
        self.assertIsNotNone(state.state)

        fwd = SimpleNamespace(sender_user=SimpleNamespace(id=777, username='newbie', first_name='Новый'))
        msg = FakeMessage(900, forward_origin=fwd)
        await people_handler.on_add_input(msg, state)
        person = db.get_person_by_tg_id(777)
        self.assertEqual(person['name'], 'Новый')
        self.assertIn('Добавил', msg.answers[-1][0])

        dup = FakeMessage(900, text='777', forward_origin=None)
        await people_handler.on_add_input(dup, FakeState({'team_id': self.team}))
        self.assertIn('уже в команде', dup.answers[-1][0])

        other_team = db.create_team('Другая')
        db.set_team_curator(other_team, 900)
        cross = FakeMessage(900, text='777', forward_origin=None)
        await people_handler.on_add_input(cross, FakeState({'team_id': other_team}))
        self.assertIn('другой команде', cross.answers[-1][0])

        named = FakeMessage(900, text='БезТелеграма', forward_origin=None)
        await people_handler.on_add_input(named, FakeState({'team_id': self.team}))
        self.assertIn('Telegram id пока нет', named.answers[-1][0])

    async def test_add_person_by_username_and_forward_hidden_sender(self):
        hidden = people_handler.from_forward(FakeMessage(900, forward_origin=SimpleNamespace(sender_user_name='Скрытый')))
        self.assertEqual(hidden, (None, None, 'Скрытый'))
        self.assertEqual(people_handler.from_forward(FakeMessage(900, forward_origin=None)), (None, None, None))

        app.bot.get_chat.side_effect = RuntimeError('no access')
        msg = FakeMessage(900, text='888', forward_origin=None)
        await people_handler.on_add_input(msg, FakeState({'team_id': self.team}))
        self.assertEqual(db.get_person_by_tg_id(888)['name'], 'id 888')

        uname_msg = FakeMessage(900, text='@NewNick', forward_origin=None)
        await people_handler.on_add_input(uname_msg, FakeState({'team_id': self.team}))
        self.assertTrue(any(p['username'] == 'NewNick' for p in db.all_people(self.team)))

        dup_uname = FakeMessage(900, text='@newnick', forward_origin=None)
        await people_handler.on_add_input(dup_uname, FakeState({'team_id': self.team}))
        self.assertIn('уже в команде', dup_uname.answers[-1][0])

    async def test_add_cancel_rename_and_delete_person(self):
        state = FakeState({'team_id': self.team})
        cb = FakeCallback(900, 'add:cancel')
        await people_handler.cb_add_cancel(cb, state)
        self.assertIsNone(state.state)
        self.assertEqual(cb.answers[-1], ('Отменил', False))

        rn_state = FakeState()
        await people_handler.cb_rename_start(FakeCallback(900, f'rn:{self.lead}'), rn_state)
        empty_msg = FakeMessage(900, text='  ')
        await people_handler.on_rename_input(empty_msg, rn_state)
        self.assertIn('Пусто', empty_msg.answers[-1][0])

        msg = FakeMessage(900, text='Анна')
        await people_handler.on_rename_input(msg, rn_state)
        self.assertEqual(db.get_person(self.lead)['name'], 'Анна')
        self.assertIsNone(rn_state.state)

        confirm_cb = FakeCallback(900, f'del:{self.lead}')
        await people_handler.cb_delete_person(confirm_cb)
        self.assertIn('Удалить', confirm_cb.message.edit_text.await_args.args[0])
        yes_cb = FakeCallback(900, f'del:{self.lead}:yes')
        await people_handler.cb_delete_person(yes_cb)
        self.assertIsNone(db.get_person(self.lead))

    async def test_resolve_tg_id_variants(self):
        msg = FakeMessage(900, text='непонятно')
        self.assertIsNone(await people_handler.resolve_tg_id(msg, self.team))
        self.assertIn('Не понял', msg.answers[-1][0])

        unknown = FakeMessage(900, text='@ghost')
        self.assertIsNone(await people_handler.resolve_tg_id(unknown, self.team))
        self.assertIn('Пока не знаю id', unknown.answers[-1][0])

        negative = FakeMessage(900, text='-555')
        self.assertIsNone(await people_handler.resolve_tg_id(negative, self.team))

        known = FakeMessage(900, text='@ANYA')
        self.assertIsNone(await people_handler.resolve_tg_id(known, self.team))

    async def test_autopilot_screen_and_settings(self):
        self.assertIn('всегда включены', autopilot_handler.auto_text(self.team))
        cb = FakeCallback(900, 'auto')
        await autopilot_handler.cb_auto(cb, FakeState({'team_id': self.team}))
        self.assertIn('Настройки расписания', cb.message.edit_text.await_args.args[0])

        toggle = FakeCallback(900, 'a:toggle')
        await autopilot_handler.cb_auto_set(toggle, FakeState({'team_id': self.team}))
        self.assertIn('всегда включены', toggle.answers[-1][0])
        self.assertTrue(db.get_flag(self.team, 'auto_enabled'))

        day = FakeCallback(900, 'a:day:5')
        await autopilot_handler.cb_auto_set(day, FakeState({'team_id': self.team}))
        self.assertEqual(db.service_days(self.team), [5])

        pub = FakeCallback(900, 'a:pub')
        await autopilot_handler.cb_auto_set(pub, FakeState({'team_id': self.team}))
        self.assertIn('всегда включены', pub.answers[-1][0])
        self.assertTrue(db.get_flag(self.team, 'auto_publish'))

        lead_menu = FakeCallback(900, 'a:lead')
        await autopilot_handler.cb_auto_set(lead_menu, FakeState({'team_id': self.team}))
        lead_set = FakeCallback(900, 'a:lead:5')
        await autopilot_handler.cb_auto_set(lead_set, FakeState({'team_id': self.team}))
        self.assertEqual(db.get_int(self.team, 'lead_days'), 5)
        autopilot_handler.auto.create_due_schedules.assert_awaited()
        autopilot_handler.auto.publish_due.assert_not_awaited()

        old_hours = db.get_int(self.team, 'publish_hours')
        hours_menu = FakeCallback(900, 'a:hours')
        await autopilot_handler.cb_auto_set(hours_menu, FakeState({'team_id': self.team}))
        hours_set = FakeCallback(900, 'a:hours:12')
        await autopilot_handler.cb_auto_set(hours_set, FakeState({'team_id': self.team}))
        self.assertEqual(db.get_int(self.team, 'publish_hours'), old_hours)
        self.assertTrue(hours_set.answers)
        self.assertFalse(any(
            b.callback_data and 'hours' in b.callback_data
            for row in autopilot_handler.kb.team_settings_menu(self.team, True).inline_keyboard
            for b in row
        ))

        db.set_team_group(self.team, -100123, 'Группа')
        clear = FakeCallback(900, 'a:chat:clear')
        await autopilot_handler.cb_auto_set(clear, FakeState({'team_id': self.team}))
        self.assertIn('Чат публикации очищен', clear.answers[-1][0])
        self.assertFalse(db.get_setting(self.team, 'publish_chat'))
        self.assertIsNone(db.get_team(self.team)['group_chat_id'])

    async def test_autopilot_chat_link_requires_username(self):
        with patch.object(autopilot_handler, 'ensure_bot_username', new=AsyncMock(return_value=None)):
            cb = FakeCallback(900, 'a:chat')
            await autopilot_handler.cb_auto_set(cb, FakeState({'team_id': self.team}))
            self.assertIn('Бот ещё подключается', cb.message.edit_text.await_args.args[0])

        with patch.object(autopilot_handler, 'ensure_bot_username', new=AsyncMock(return_value='my_bot')):
            cb = FakeCallback(900, 'a:chat')
            await autopilot_handler.cb_auto_set(cb, FakeState({'team_id': self.team}))
            self.assertEqual(PENDING_GROUP_LINK[900], ('link', self.team))
            self.assertEqual(
                cb.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[-1][0].callback_data,
                f'tm:{self.team}:cat:settings',
            )


if __name__ == '__main__':
    unittest.main()
