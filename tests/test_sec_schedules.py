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
import assignments
import db
import scheduler
from access import esc
from handlers import schedules as schedules_handler


class FakeState:
    def __init__(self, data: dict | None = None):
        self.data = dict(data or {})

    async def get_data(self) -> dict:
        return self.data

    async def update_data(self, **kwargs) -> None:
        self.data.update(kwargs)

    async def set_state(self, state) -> None:
        self.state = state

    async def clear(self) -> None:
        self.data = {}


class FakeCallback:
    def __init__(self, user_id: int, data: str, chat_id: int = -100123):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.answers = []
        self.message = SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            edit_text=AsyncMock(),
        )

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))


class ScheduleSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.iso = (date.today() + timedelta(days=7)).isoformat()
        self.curator_id = 900
        db.set_team_curator(self.team, self.curator_id)

    async def asyncTearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_username_escaped_in_html_render_and_raw_in_plain(self):
        pid = db.add_person(self.team, 'Иван <i>', '<b>bad</b>&x', [(self.sound, 'responsible')])
        with db.conn() as c:
            c.execute('UPDATE people SET tg_id = NULL WHERE id = ?', (pid,))
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, pid, 'pending')

        html_text = scheduler.render(sid, mentions=True)
        self.assertIn('@&lt;b&gt;bad&lt;/b&gt;&amp;x', html_text)
        self.assertIn('Иван &lt;i&gt;', html_text)
        self.assertNotIn('<b>bad</b>', html_text)

        plain_text = scheduler.render(sid, mentions=False)
        self.assertIn('@<b>bad</b>&x', plain_text)
        self.assertIn('Иван <i>', plain_text)
        self.assertNotIn('&lt;b&gt;', plain_text)

        row = {'name': 'Иван', 'username': '<b>bad</b>', 'tg_id': None}
        self.assertEqual(scheduler._mention(row, True), 'Иван @&lt;b&gt;bad&lt;/b&gt;')
        self.assertEqual(scheduler._mention(row, False), 'Иван @<b>bad</b>')

    async def test_render_escapes_role_emoji_and_description_only_in_html(self):
        db.update_role(self.team, self.sound, emoji='<b>', title='Звук <u>', plural='Звуки <u>')
        sid = db.create_schedule(self.team, self.iso)
        pid = db.add_person(self.team, 'Аня', None, [(self.sound, 'responsible')])
        db.put_assignment(sid, self.sound, 0, pid, 'pending')
        db.set_schedule_description(sid, 'Описание <script> &')

        html_text = scheduler.render(sid, mentions=True)
        self.assertIn('&lt;b&gt; Звук &lt;u&gt;', html_text)
        self.assertIn('Описание &lt;script&gt; &amp;', html_text)
        self.assertNotIn('<u>', html_text)
        self.assertNotIn('<script>', html_text)

        plain_text = scheduler.render(sid, mentions=False)
        self.assertIn('<b> Звук <u>', plain_text)
        self.assertIn('Описание <script> &', plain_text)

    async def test_service_sheet_plain_text_and_single_escape_in_html_consumers(self):
        title = 'Роль <r> & "x"'
        db.update_role(self.team, self.sound, title=title, plural=title)
        pid = db.add_person(self.team, 'Иван <b> & Ко', None, [(self.sound, 'responsible')])
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, pid, 'confirmed')

        sheet = scheduler.service_sheet_text(sid)
        self.assertIn('Иван <b> & Ко', sheet)
        self.assertIn(title, sheet)
        self.assertNotIn('&lt;', sheet)
        self.assertNotIn('&amp;', sheet)

        cb = FakeCallback(self.curator_id, f'sh:{self.iso}:{self.team}')
        send_ok = SimpleNamespace(message_id=555)
        with patch.object(app.bot, 'send_message', new=AsyncMock(return_value=send_ok)) as send_mock:
            await schedules_handler.open_sheet(cb, self.team, self.iso)

        send_mock.assert_awaited_once()
        body = send_mock.await_args.args[1]
        self.assertEqual(body, f'<pre>{esc(sheet)}</pre>')
        self.assertIn('Иван &lt;b&gt; &amp; Ко', body)
        self.assertIn('Роль &lt;r&gt; &amp; "x"', body)
        self.assertNotIn('&amp;lt;', body)
        self.assertNotIn('&amp;amp;', body)

        db.save_sheet_message(sid, str(cb.message.chat.id), '555')
        with patch.object(app.bot, 'edit_message_text', new=AsyncMock()) as edit_mock:
            ok = await assignments.sync_service_sheet(sid)
        self.assertTrue(ok)
        edited = edit_mock.await_args.args[0]
        self.assertEqual(edited, f'<pre>{esc(sheet)}</pre>')
        self.assertNotIn('&amp;lt;', edited)

    async def test_cb_add_trainee_escapes_role_title_and_emoji(self):
        db.update_role(self.team, self.sound, emoji='<b>', title='<a href="https://evil">Клик</a>')
        db.create_schedule(self.team, self.iso)
        cb = FakeCallback(self.curator_id, f'ta:{self.iso}:{self.sound}:{self.team}')
        await schedules_handler.cb_add_trainee(cb, FakeState({'team_id': self.team}))

        cb.message.edit_text.assert_awaited_once()
        text = cb.message.edit_text.await_args.args[0]
        self.assertIn('&lt;a href="https://evil"&gt;Клик&lt;/a&gt;', text)
        self.assertIn('&lt;b&gt;', text)
        self.assertNotIn('<a href=', text)
        self.assertNotIn('<b>', text)

    async def test_card_text_escapes_role_emoji(self):
        db.update_role(self.team, self.sound, emoji='<b>', title='Звук <i>')
        sid = db.create_schedule(self.team, self.iso)
        pid = db.add_person(self.team, 'Аня', None, [(self.sound, 'responsible')])
        db.put_assignment(sid, self.sound, 0, pid, 'pending')

        text = schedules_handler.card_text(self.team, self.iso)
        self.assertIn('&lt;b&gt; Звук &lt;i&gt;', text)
        self.assertNotIn('<b> Звук', text)

    async def test_malformed_callbacks_answered_without_exceptions(self):
        for data in ('ta:x', 'ta', 'ta:', 'ta::', 'ta:2026-01-01:sound:²'):
            cb = FakeCallback(self.curator_id, data)
            await schedules_handler.cb_add_trainee(cb, FakeState({'team_id': self.team}))
            self.assertTrue(cb.answers, data)

        for data in ('tp:x', 'tp', 'tp:2026-01-01'):
            cb = FakeCallback(self.curator_id, data)
            await schedules_handler.cb_add_trainee_person(cb, FakeState({'team_id': self.team}))
            self.assertTrue(cb.answers, data)

        cb = FakeCallback(self.curator_id, 'br:1')
        await schedules_handler.cb_reservation(cb, FakeState({'team_id': self.team}))
        self.assertTrue(cb.answers)


if __name__ == '__main__':
    unittest.main()
