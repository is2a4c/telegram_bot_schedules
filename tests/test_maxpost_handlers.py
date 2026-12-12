import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject

import app
import config
import db
from handlers import maxpost as mx
from fakes import FakeCallback, FakeMessage, FakeState


class MaxPostHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.old_admins = config.ADMINS
        config.ADMINS = (42,)
        mx.max_publishing.clear()

    async def asyncTearDown(self):
        mx.max_publishing.clear()
        config.ADMINS = self.old_admins
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_draft_status_and_unknown_links(self):
        draft = mx.empty_draft()
        self.assertIn('Пришли хотя бы одну ссылку', mx.max_status(draft))

        links, rest, unknown = mx.max_apply(
            draft,
            'Анонс https://youtu.be/abc123 https://example.com/unknown',
        )
        self.assertEqual(links['youtube'], 'https://youtu.be/abc123')
        self.assertEqual(rest, 'Анонс')
        self.assertIn('example.com', mx.max_unknown_note(unknown))
        self.assertEqual(mx.max_unknown_note([]), '')
        self.assertIn('YouTube', mx.max_status(draft))

    async def test_publish_telegram_photo_and_bad_request_fallback(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, 'https://youtu.be/abc123')
        draft['photo'] = 'file-id'

        with patch.object(app.bot, 'send_photo', new=AsyncMock(return_value=SimpleNamespace(message_id=5))) as photo:
            sent = await mx.publish_telegram('-100123', draft)
        self.assertEqual(sent.message_id, 5)
        photo.assert_awaited_once()

        err = TelegramBadRequest(method=SimpleNamespace(), message='bad photo')
        with (
            patch.object(app.bot, 'send_document', new=AsyncMock(side_effect=err)),
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=6))) as text,
        ):
            draft.pop('photo')
            draft['file'] = 'doc-id'
            sent = await mx.publish_telegram('-100123', draft)
        self.assertEqual(sent.message_id, 6)
        self.assertIn('https://youtu.be/abc123', text.await_args.args[1])

    async def test_maxpost_publish_requires_links_and_channels(self):
        state = FakeState({'maxpost': mx.empty_draft()})
        cb = FakeCallback(42, 'mx:go')
        await mx.cb_maxpost_publish(cb, state)
        self.assertEqual(cb.answers[-1], ('Сначала пришли ссылку', True))

        mx.max_apply(state.data['maxpost'], 'https://youtu.be/abc123')
        with patch.object(mx, 'MAX_BOT_TOKEN', ''), patch.object(mx, 'max_ready', return_value=False), patch.object(mx, 'tg_ready', return_value=False):
            await mx.cb_maxpost_publish(cb, state)
        self.assertEqual(cb.answers[-1], ('Каналы не настроены', True))
        self.assertIn('Не опубликовать', cb.message.answers[-1][0])

    async def test_maxpost_publish_success_and_retry_lock(self):
        state = FakeState({'maxpost': mx.empty_draft()})
        mx.max_apply(state.data['maxpost'], 'Анонс https://youtu.be/abc123')
        cb = FakeCallback(42, 'mx:go')
        buf = io.BytesIO(b'img')

        with (
            patch.object(mx, 'MAX_BOT_TOKEN', 'token'),
            patch.object(mx, 'max_channel', return_value='max-chan'),
            patch.object(mx, 'max_ready', return_value=True),
            patch.object(mx, 'tg_ready', return_value=True),
            patch.object(mx, 'tg_post_channel', return_value='-100123'),
            patch.object(mx.max_post, 'publish', new=AsyncMock(return_value=({'message_id': 9}, 'photo'))),
            patch.object(mx, 'publish_telegram', new=AsyncMock(return_value=SimpleNamespace(message_id=11))),
            patch.object(app.bot, 'download', new=AsyncMock(return_value=buf)),
            patch.object(mx.mirror, 'ignore'),
        ):
            await mx.cb_maxpost_publish(cb, state)

        self.assertIsNone(state.state)
        self.assertTrue(any('Опубликовано' in text for text, _ in cb.message.answers))
        self.assertNotIn(42, mx.max_publishing)

    async def test_postchannel_mirror_and_editors_management(self):
        await mx.cmd_postchannel(FakeMessage(42), CommandObject(command='postchannel', args='123456'))
        self.assertEqual(db.get_app_setting('tg_post_chat_id'), '-100123456')

        off = FakeMessage(42)
        await mx.cmd_mirror(off, CommandObject(command='mirror', args='off'))
        self.assertEqual(db.get_app_setting('mirror_enabled'), '0')
        self.assertIn('Зеркало выключено', off.answers[-1][0])

        state = FakeState()
        await mx.cb_editor_add(FakeCallback(42, 'ed:add'), state)
        msg = FakeMessage(42, text='888')
        with (
            patch.object(app.bot, 'get_chat', new=AsyncMock(
                return_value=SimpleNamespace(first_name='Редактор', username='ed', title=None)
            )),
            patch.object(app.bot, 'send_message', new=AsyncMock()),
        ):
            await mx.on_editor_input(msg, state)
        self.assertTrue(db.is_editor(888))

        bad = FakeMessage(42, text='@unknown')
        await mx.on_editor_input(bad, FakeState())
        self.assertIn('Не понял', bad.answers[-1][0])

        rm = FakeCallback(42, 'ed:del:888')
        await mx.cb_editor_del(rm, state)
        self.assertFalse(db.is_editor(888))

    async def test_on_channel_post_logs_mirror_failure(self):
        with (
            patch.object(mx.mirror, 'on_tg_post', new=AsyncMock(side_effect=RuntimeError('max down'))),
            self.assertLogs('media_bot', level='ERROR') as logs,
        ):
            await mx.on_channel_post(FakeMessage(42))
        self.assertTrue(any('не удалось переслать пост' in line for line in logs.output))


if __name__ == '__main__':
    unittest.main()
