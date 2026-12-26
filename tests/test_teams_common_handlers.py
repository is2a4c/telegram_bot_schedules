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

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import CommandObject

import app
import config
import db
import notifier
from handlers import common as common_handler
from handlers import teams as teams_handler
from fakes import FakeCallback, FakeMessage, FakeState


class TeamsAndCommonHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        db.set_team_curator(self.team, 900)
        self.iso = (date.today() + timedelta(days=5)).isoformat()
        self.old_admins = config.ADMINS
        config.ADMINS = (42,)
        self.patches = [
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=10))),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        config.ADMINS = self.old_admins
        common_handler.PENDING_GROUP_LINK.clear()
        common_handler.PENDING_TOPIC_PICK.clear()
        common_handler.PENDING_TOPIC_NAME.clear()
        app.BOT_USERNAME = ''
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_create_team_and_open_card_by_role_curator(self):
        state = FakeState()
        await teams_handler.cb_team_add(FakeCallback(42, 'team_add'), state)
        msg = FakeMessage(42, text='Молодёжное')
        await teams_handler.on_team_name(msg, state)
        new_team = next(t for t in db.all_teams() if t['name'] == 'Молодёжное')
        self.assertEqual(db.roles_for_team(new_team['id']), [])
        db.add_role(new_team['id'], '📹', 'Оператор', 1, key='cam')
        self.assertEqual(len(db.roles_for_team(new_team['id'])), 1)

        db.add_person_by_tg_id(self.team, 555)
        db.add_role_curator(self.team, self.sound, 555)
        cb = FakeCallback(555, f'tm:{self.team}')
        await teams_handler.cb_team(cb, FakeState())
        self.assertIn('Ты куратор роли', cb.message.edit_text.await_args.args[0])

        denied = FakeCallback(555, f'tm:{self.team}:cat:settings')
        await teams_handler.cb_team(denied, FakeState())
        self.assertEqual(denied.answers[-1], ('Раздел недоступен', True))

    async def test_team_categories_priority_and_role_crud(self):
        for cat in ('work', 'team', 'auto', 'settings'):
            cb = FakeCallback(900, f'tm:{self.team}:cat:{cat}')
            await teams_handler.cb_team(cb, FakeState())
            self.assertTrue(cb.message.edit_text.await_count == 1)

        prio = FakeCallback(900, f'tm:{self.team}:priority')
        await teams_handler.cb_team(prio, FakeState())
        self.assertIn('Приоритет', prio.message.edit_text.await_args.args[0])

        state = FakeState()
        await teams_handler.cb_team(FakeCallback(42, f'tm:{self.team}:role_add'), state)
        add_msg = FakeMessage(42, text='📹 Видео 2')
        await teams_handler.on_role_input(add_msg, state)
        self.assertEqual(db.role_by_key(self.team, 'video').slots, 2)

        edit_state = FakeState()
        await teams_handler.cb_team(FakeCallback(42, f'tm:{self.team}:role_edit:video'), edit_state)
        edit_msg = FakeMessage(42, text='🎬 Видеооператоры 3')
        await teams_handler.on_role_input(edit_msg, edit_state)
        self.assertEqual(db.role_by_key(self.team, 'video').slots, 3)

        combine = FakeCallback(42, f'tm:{self.team}:role_combine:video')
        await teams_handler.cb_team(combine, FakeState())
        self.assertFalse(db.role_by_key(self.team, 'video').combine)
        self.assertTrue(combine.answers)

        confirm = FakeCallback(42, f'tm:{self.team}:role_del:video')
        await teams_handler.cb_team(confirm, FakeState())
        yes = FakeCallback(42, f'tm:{self.team}:role_del:video:yes')
        await teams_handler.cb_team(yes, FakeState())
        self.assertIsNone(db.role_by_key(self.team, 'video'))

    async def test_role_curators_assign_and_remove(self):
        person = db.add_person_by_tg_id(self.team, 555)
        state = FakeState()
        await teams_handler.cb_team(FakeCallback(900, f'tm:{self.team}:rcur_add:{self.sound}'), state)
        msg = FakeMessage(900, text='555')
        await teams_handler.on_role_curator_input(msg, state)
        self.assertEqual(db.curated_roles(self.team, 555), {self.sound})

        rm = FakeCallback(900, f'tm:{self.team}:rcur_del:{self.sound}:555')
        await teams_handler.cb_team(rm, FakeState())
        self.assertEqual(db.curated_roles(self.team, 555), set())
        self.assertEqual(db.get_person(person)['tg_id'], 555)

    async def test_service_time_and_clear(self):
        db.set_setting(self.team, 'service_days', '5')
        state = FakeState()
        await teams_handler.cb_team(FakeCallback(900, f'tm:{self.team}:service_time:5'), state)
        bad = FakeMessage(900, text='25:99')
        await teams_handler.on_service_time(bad, state)
        self.assertIn('Не понял', bad.answers[-1][0])

        ok = FakeMessage(900, text='10:00')
        await teams_handler.on_service_time(ok, state)
        self.assertEqual(db.service_start_times(self.team)[5], '10:00')

        clear = FakeCallback(900, f'tm:{self.team}:service_time_clear')
        await teams_handler.cb_team(clear, FakeState())
        clear_yes = FakeCallback(900, f'tm:{self.team}:service_time_clear:yes')
        await teams_handler.cb_team(clear_yes, FakeState())
        self.assertEqual(db.service_start_times(self.team), {})

    async def test_group_link_and_team_delete(self):
        with patch('handlers.autopilot.ensure_bot_username', new=AsyncMock(return_value='my_bot')):
            cb = FakeCallback(900, f'tm:{self.team}:group')
            await teams_handler.cb_team(cb, FakeState())
            self.assertEqual(common_handler.PENDING_GROUP_LINK[900], ('link', self.team))

        msg = FakeMessage(900, chat_type='supergroup', chat_id=-1001)
        msg.chat.title = 'Общая группа'
        await common_handler.handle_group_start(msg, CommandObject(command='start', args=f'link_{self.team}'))
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -1001)
        self.assertEqual(db.get_setting(self.team, 'publish_chat'), '-1001')

        confirm = FakeCallback(42, f'tm:{self.team}:del')
        await teams_handler.cb_team(confirm, FakeState())
        yes = FakeCallback(42, f'tm:{self.team}:del:yes')
        await teams_handler.cb_team(yes, FakeState())
        self.assertIsNone(db.get_team(self.team))

    async def test_membership_channel_guard_and_forum_topic_flow(self):
        event = SimpleNamespace(
            chat=SimpleNamespace(type='channel', id=-100999, title='Канал'),
            new_chat_member=SimpleNamespace(status='administrator'),
            from_user=SimpleNamespace(id=555),
        )
        await common_handler.on_bot_membership_changed(event)
        self.assertEqual(db.get_app_setting('tg_post_chat_id'), '')

        event.from_user.id = 42
        await common_handler.on_bot_membership_changed(event)
        self.assertEqual(db.get_app_setting('tg_post_chat_id'), '-100999')

        common_handler.PENDING_GROUP_LINK[900] = ('pub', self.team)
        forum_event = SimpleNamespace(
            chat=SimpleNamespace(type='supergroup', id=-1005, title='Форум', is_forum=True),
            new_chat_member=SimpleNamespace(status='administrator'),
            from_user=SimpleNamespace(id=900),
        )
        await common_handler.on_bot_membership_changed(forum_event)
        self.assertEqual(common_handler.PENDING_TOPIC_PICK[900][1], -1005)

        topic_msg = FakeMessage(900, chat_type='supergroup', chat_id=-1005, message_thread_id=77)
        topic_msg.from_user.is_bot = False
        await common_handler.on_group_message(topic_msg)
        self.assertNotIn(900, common_handler.PENDING_TOPIC_PICK)
        self.assertNotIn(900, common_handler.PENDING_TOPIC_NAME)
        self.assertEqual(db.get_setting(self.team, 'publish_thread_id'), '77')
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -1005)
        self.assertEqual(db.get_setting(self.team, 'publish_chat'), '-1005')

        relink = FakeMessage(900, chat_type='supergroup', chat_id=-1006)
        relink.chat.title = 'Новая группа'
        await common_handler.handle_group_start(
            relink, CommandObject(command='start', args=f'link_{self.team}')
        )
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -1006)
        self.assertEqual(db.get_setting(self.team, 'publish_chat'), '-1006')
        self.assertEqual(db.get_setting(self.team, 'publish_thread_id'), '')

    async def test_start_menu_help_and_error_handler(self):
        linked = db.add_person_by_tg_id(self.team, 700)
        db.set_skill(linked, self.sound, 'responsible')
        msg = FakeMessage(700)
        await common_handler.cmd_start(msg, FakeState())
        self.assertIn('Привет', msg.answers[-1][0])

        stranger = FakeMessage(701)
        await common_handler.cmd_start(stranger, FakeState())
        self.assertIn('пока нет в списке', stranger.answers[-1][0])

        help_msg = FakeMessage(700)
        await common_handler.cmd_help(help_msg)
        self.assertIn('откликнуться', help_msg.answers[-1][0])

        admin_msg = FakeMessage(900)
        await common_handler.cmd_start(admin_msg, FakeState())
        self.assertIn('Расписания команды', admin_msg.answers[-1][0])

        stale = FakeCallback(900, 'menu')
        not_modified = FakeCallback(900, 'menu')
        network = FakeCallback(900, 'menu')
        for exc, cb in (
            (TelegramBadRequest(method=SimpleNamespace(), message='query is too old'), stale),
            (TelegramBadRequest(method=SimpleNamespace(), message='message is not modified'), not_modified),
            (TelegramNetworkError(method=SimpleNamespace(), message='timeout'), network),
        ):
            event = SimpleNamespace(exception=exc, update=SimpleNamespace(callback_query=cb))
            self.assertTrue(await common_handler.on_error(event))
        self.assertEqual(not_modified.answers, [(None, False)])
        self.assertTrue(network.answers)

    async def test_notifier_and_access_helpers(self):
        sent = []

        async def send(chat_id, text, **kwargs):
            if chat_id == 900:
                raise RuntimeError('blocked')
            sent.append(chat_id)
            return SimpleNamespace(message_id=1)

        with patch.object(app.bot, 'send_message', side_effect=send):
            delivered = await notifier.notify_team(self.team, 'Привет', role=self.sound)
        self.assertEqual(delivered, 1)
        self.assertEqual(sent, [42])

        db.set_setting(self.team, 'publish_thread_id', '12')
        self.assertEqual(notifier.publish_kwargs(self.team), {'message_thread_id': 12})

        with patch.object(db, 'get_person', return_value=None):
            self.assertEqual(notifier._person_display(999), 'бывший участник')
        self.assertIn('Аня', notifier._person_display(
            db.add_person(self.team, 'Аня', 'anya', [])
        ))
        linked = db.add_person_by_tg_id(self.team, 700)
        self.assertIn('tg://user?id=700', notifier._person_display(linked))


if __name__ == '__main__':
    unittest.main()
