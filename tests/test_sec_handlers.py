import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import config
import db
from handlers import autopilot as autopilot_handler
from handlers import common as common_handler
from handlers import people as people_handler
from handlers import teams as teams_handler

try:
    from tests.fakes import FakeCallback, FakeMessage, FakeState
except ImportError:
    from fakes import FakeCallback, FakeMessage, FakeState


def callback_data(markup):
    return [
        btn.callback_data
        for row in markup.inline_keyboard
        for btn in row
        if btn.callback_data
    ]


class SecurityHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Команда')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        db.set_team_curator(self.team, 900)
        self.person = db.add_person(self.team, 'Аня', 'anya', [('sound', 'responsible')])
        self.old_admins = config.ADMINS
        config.ADMINS = (42,)
        self.patches = [
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=10))),
            patch.object(app.bot, 'get_chat', new=AsyncMock(
                return_value=SimpleNamespace(first_name='Борис', username='boris', title=None)
            )),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        config.ADMINS = self.old_admins
        common_handler.clear_pending_for_user(900)
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_chat_title_escaped_in_auto_text_and_picker(self):
        title = '<b>Зал</b> <a href="https://evil">x</a>'
        db.set_setting(self.team, 'publish_chat_title', title)
        text = autopilot_handler.auto_text(self.team)
        self.assertIn('&lt;b&gt;Зал&lt;/b&gt; &lt;a href="https://evil"&gt;x&lt;/a&gt;', text)
        self.assertNotIn('<a href=', text)

        with patch.object(autopilot_handler, 'ensure_bot_username', new=AsyncMock(return_value='my_bot')):
            cb = FakeCallback(900, f'tm:{self.team}:group')
            await autopilot_handler.open_chat_picker(cb, self.team)
        rendered = cb.message.edit_text.await_args.args[0]
        self.assertIn('&lt;b&gt;Зал&lt;/b&gt;', rendered)
        self.assertNotIn('<b>Зал</b>', rendered)

    async def test_learned_text_and_team_text_escape_html(self):
        role = SimpleNamespace(emoji='<i>🎧</i>', title='<b>Звук</b> & свет')
        with patch.object(common_handler.scheduler, 'learned_summary', return_value=[(role, [])]):
            text = common_handler.learned_text(self.team)
        self.assertIn('&lt;i&gt;🎧&lt;/i&gt; <b>&lt;b&gt;Звук&lt;/b&gt; &amp; свет</b>', text)
        self.assertNotIn('<b>Звук</b>', text)

        bad_team_id = db.create_team('<b>Команда</b> & Co')
        ttext = teams_handler.team_text(db.get_team(bad_team_id))
        self.assertIn('<b>&lt;b&gt;Команда&lt;/b&gt; &amp; Co</b>', ttext)

    async def test_role_curator_cannot_add_people_team_curator_can(self):
        db.add_person_by_tg_id(self.team, 555)
        db.add_role_curator(self.team, self.sound, 555)

        markup = people_handler.roster_kb(self.team, 555)
        self.assertNotIn('add', callback_data(markup))
        self.assertIn('add', callback_data(people_handler.roster_kb(self.team, 900)))

        state = FakeState({'team_id': self.team})
        await people_handler.cb_add(FakeCallback(555, 'add'), state)
        self.assertIsNone(state.state)

        before = len(db.all_people(self.team))
        input_state = FakeState({'team_id': self.team}, state=people_handler.AddPerson.waiting)
        msg = FakeMessage(555, text='@sneaky', forward_origin=None)
        await people_handler.on_add_input(msg, input_state)
        self.assertEqual(len(db.all_people(self.team)), before)
        self.assertIsNone(input_state.state)
        self.assertIn('Добавлять людей может только куратор команды', msg.answers[-1][0])

        curator_state = FakeState({'team_id': self.team})
        await people_handler.cb_add(FakeCallback(900, 'add'), curator_state)
        self.assertEqual(curator_state.state, people_handler.AddPerson.waiting)
        ok_msg = FakeMessage(900, text='@Valid_Nick123', forward_origin=None)
        await people_handler.on_add_input(ok_msg, curator_state)
        self.assertTrue(any(p['username'] == 'Valid_Nick123' for p in db.all_people(self.team)))
        self.assertIn('Добавил', ok_msg.answers[-1][0])

        p_kb = people_handler.person_kb(self.person, self.team, 555)
        datas = callback_data(p_kb)
        self.assertIn(f'sk:{self.person}:{self.sound}', datas)
        self.assertNotIn(f'del:{self.person}', datas)

    async def test_username_validation_rejects_html_and_spaces(self):
        before = len(db.all_people(self.team))
        for bad in ('@evil<b>', '@bad nick', '@', '@' + 'a' * 65, '@ник'):
            state = FakeState({'team_id': self.team}, state=people_handler.AddPerson.waiting)
            msg = FakeMessage(900, text=bad, forward_origin=None)
            await people_handler.on_add_input(msg, state)
            self.assertEqual(len(db.all_people(self.team)), before)
            self.assertEqual(state.state, people_handler.AddPerson.waiting)
            self.assertIn('Ник должен содержать только латинские буквы, цифры и _', msg.answers[-1][0])

    async def test_skill_and_id_callbacks_defensive_parsing_and_role_check(self):
        bad_cb = FakeCallback(42, 'sk:bad')
        await people_handler.cb_skill(bad_cb)
        self.assertEqual(bad_cb.answers[-1], ('Некорректная кнопка', True))

        extra = FakeCallback(42, f'sk:{self.person}:sound:extra')
        await people_handler.cb_skill(extra)
        self.assertEqual(extra.answers[-1], ('Некорректная кнопка', True))

        before_skills = [tuple(s) for s in db.skills_of(self.person)]
        ghost_cb = FakeCallback(42, f'sk:{self.person}:nonexistent_role')
        await people_handler.cb_skill(ghost_cb)
        self.assertEqual(ghost_cb.answers[-1], ('Этой роли больше нет', True))
        self.assertEqual([tuple(s) for s in db.skills_of(self.person)], before_skills)

        for handler in (people_handler.cb_toggle_active, people_handler.cb_delete_person):
            for data in ('tg:abc', 'tg:', 'del:xyz', 'del:'):
                cb = FakeCallback(900, data)
                await handler(cb)
                self.assertEqual(cb.answers[-1], ('Некорректная кнопка', True))

        rn_cb = FakeCallback(900, 'rn:notanint')
        await people_handler.cb_rename_start(rn_cb, FakeState())
        self.assertEqual(rn_cb.answers[-1], ('Некорректная кнопка', True))


if __name__ == '__main__':
    unittest.main()
