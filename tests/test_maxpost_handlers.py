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
        with patch.object(mx, 'MAX_BOT_TOKEN', ''), \
                patch.object(mx, 'max_ready', return_value=False), \
                patch.object(mx, 'tg_ready', return_value=False):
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
        self.assertTrue(any('Готово, опубликовал' in text for text, _ in cb.message.answers))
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
            patch.object(mx.mirror, 'enabled', return_value=True),
            patch.object(mx.mirror, '_is_tg_channel', return_value=True),
            patch.object(mx.mirror, 'on_tg_post', new=AsyncMock(side_effect=RuntimeError('max down'))),
            self.assertLogs('media_bot', level='ERROR') as logs,
        ):
            await mx.on_channel_post(FakeMessage(42))
        self.assertTrue(any('не удалось переслать пост' in line for line in logs.output))

    async def test_on_channel_post_skips_foreign_or_disabled(self):
        from aiogram.dispatcher.event.bases import SkipHandler

        with (
            patch.object(mx.mirror, 'enabled', return_value=False),
            patch.object(mx.mirror, 'on_tg_post', new=AsyncMock()) as mirror_post,
        ):
            with self.assertRaises(SkipHandler):
                await mx.on_channel_post(FakeMessage(42))
            mirror_post.assert_not_awaited()

        with (
            patch.object(mx.mirror, 'enabled', return_value=True),
            patch.object(mx.mirror, '_is_tg_channel', return_value=False),
            patch.object(mx.mirror, 'on_tg_post', new=AsyncMock()) as mirror_post,
        ):
            with self.assertRaises(SkipHandler):
                await mx.on_channel_post(FakeMessage(42))
            mirror_post.assert_not_awaited()


    async def test_single_channel_publish_completes_and_keeps_team_id(self):
        state = FakeState({'maxpost': mx.empty_draft(), 'team_id': 77})
        mx.max_apply(state.data['maxpost'], 'Анонс https://youtu.be/abc123')
        cb = FakeCallback(42, 'mx:go')
        with (
            patch.object(mx, 'max_ready', return_value=False),
            patch.object(mx, 'tg_ready', return_value=True),
            patch.object(mx, 'tg_post_channel', return_value='-100123'),
            patch.object(mx, 'publish_telegram', new=AsyncMock(return_value=SimpleNamespace(message_id=5))),
            patch.object(mx.mirror, 'ignore', side_effect=RuntimeError('mirror_map locked')),
            patch.object(mx, 'show_teams_screen', new=AsyncMock()),
        ):
            await mx.cb_maxpost_publish(cb, state)
        self.assertIsNone(state.state)
        self.assertEqual(state.data, {'team_id': 77})
        self.assertTrue(any('Готово, опубликовал' in text for text, _ in cb.message.answers))

        state = FakeState({'maxpost': mx.empty_draft(), 'team_id': 88})
        mx.max_apply(state.data['maxpost'], 'Анонс https://youtu.be/abc123')
        cb2 = FakeCallback(42, 'mx:go')
        payload = {'message': {'body': {'mid': 'mx-only-1'}}}
        with (
            patch.object(mx, 'max_ready', return_value=True),
            patch.object(mx, 'tg_ready', return_value=False),
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx, 'max_channel', return_value='max-chan'),
            patch.object(mx.max_post, 'publish', new=AsyncMock(return_value=(payload, 'кнопки'))),
            patch.object(mx.mirror, 'ignore'),
            patch.object(mx, 'show_teams_screen', new=AsyncMock()),
        ):
            await mx.cb_maxpost_publish(cb2, state)
        self.assertIsNone(state.state)
        self.assertEqual(state.data, {'team_id': 88})
        self.assertTrue(any('Готово, опубликовал' in text for text, _ in cb2.message.answers))

    async def test_republish_edits_sent_posts_in_place(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, 'Первый https://youtu.be/abc123')
        draft.update(
            sent_max=True, sent_max_mid='mx-10',
            sent_tg=True, sent_tg_message_id=10, sent_tg_chat='-100123',
        )
        draft['text'] = 'Второй текст'
        state = FakeState({'maxpost': draft})
        cb = FakeCallback(42, 'mx:go')
        client = SimpleNamespace(edit_message=AsyncMock(return_value={'success': True}))
        with (
            patch.object(mx, 'max_ready', return_value=True),
            patch.object(mx, 'tg_ready', return_value=True),
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx, 'max_channel', return_value='max-chan'),
            patch.object(mx, 'tg_post_channel', return_value='-100123'),
            patch.object(mx.max_post, 'MaxClient', return_value=client),
            patch.object(mx.max_post, 'publish', new=AsyncMock()) as fresh_publish,
            patch.object(mx, 'publish_telegram', new=AsyncMock()) as fresh_tg,
            patch.object(app.bot, 'edit_message_text', new=AsyncMock()) as edit_tg,
            patch.object(mx, 'show_teams_screen', new=AsyncMock()),
        ):
            await mx.cb_maxpost_publish(cb, state)
        client.edit_message.assert_awaited_once()
        self.assertEqual(client.edit_message.await_args.args[0], 'mx-10')
        self.assertEqual(client.edit_message.await_args.args[1], 'Второй текст')
        edit_tg.assert_awaited_once()
        self.assertEqual(edit_tg.await_args.kwargs['text'], 'Второй текст')
        self.assertEqual(edit_tg.await_args.kwargs['message_id'], 10)
        fresh_publish.assert_not_awaited()
        fresh_tg.assert_not_awaited()
        self.assertIsNone(state.state)

    async def test_failed_edit_keeps_partial_draft_despite_old_sent_flag(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, 'Текст https://youtu.be/abc123')
        draft.update(sent_max=True, sent_max_mid='mx-sent')
        state = FakeState({'maxpost': draft}, state=mx.MaxPost.collecting.state)
        cb = FakeCallback(42, 'mx:go')
        client = SimpleNamespace(
            edit_message=AsyncMock(side_effect=mx.max_post.MaxError('timeout', status=504))
        )
        with (
            patch.object(mx, 'max_ready', return_value=True),
            patch.object(mx, 'tg_ready', return_value=False),
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx.max_post, 'MaxClient', return_value=client),
            patch.object(mx.max_post, 'publish', new=AsyncMock()) as fresh_pub,
        ):
            await mx.cb_maxpost_publish(cb, state)
        fresh_pub.assert_not_awaited()
        self.assertIsNotNone(state.state)
        self.assertTrue(any('не везде' in text for text, _ in cb.message.answers))

    async def test_edit_not_modified_and_not_found_never_republishes(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, 'Текст https://youtu.be/abc123')
        draft.update(
            sent_max=True, sent_max_mid='mx-old',
            sent_tg=True, sent_tg_message_id=9, sent_tg_chat='-100123',
        )
        state = FakeState({'maxpost': draft}, state=mx.MaxPost.collecting.state)
        cb = FakeCallback(42, 'mx:go')
        not_modified = TelegramBadRequest(
            method=SimpleNamespace(), message='Bad Request: message is not modified')
        client = SimpleNamespace(
            edit_message=AsyncMock(side_effect=mx.max_post.MaxError('message_not_found', status=404))
        )
        fresh_payload = {'message': {'body': {'mid': 'mx-new'}}}
        with (
            patch.object(mx, 'max_ready', return_value=True),
            patch.object(mx, 'tg_ready', return_value=True),
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx, 'max_channel', return_value='max-chan'),
            patch.object(mx, 'tg_post_channel', return_value='-100123'),
            patch.object(mx.max_post, 'MaxClient', return_value=client),
            patch.object(mx.max_post, 'publish', new=AsyncMock(return_value=(fresh_payload, 'кнопки'))) as fresh_pub,
            patch.object(app.bot, 'edit_message_text', new=AsyncMock(side_effect=not_modified)),
            patch.object(mx, 'show_teams_screen', new=AsyncMock()),
        ):
            await mx.cb_maxpost_publish(cb, state)
        fresh_pub.assert_not_awaited()
        self.assertIsNotNone(state.state)
        self.assertTrue(any('не везде' in text for text, _ in cb.message.answers))

    async def test_telegram_not_found_edit_never_republishes(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, 'Текст https://youtu.be/abc123')
        draft.update(sent_tg=True, sent_tg_message_id=9, sent_tg_chat='-100123')
        error = TelegramBadRequest(method=SimpleNamespace(), message='Bad Request: message to edit not found')
        with (
            patch.object(app.bot, 'edit_message_text', new=AsyncMock(side_effect=error)),
            patch.object(mx, 'publish_telegram', new=AsyncMock()) as fresh_tg,
        ):
            ok, _ = await mx._send_or_edit_tg(draft)
        self.assertFalse(ok)
        fresh_tg.assert_not_awaited()

    async def test_collecting_requires_rights_and_private_chat(self):
        draft = mx.empty_draft()
        state = FakeState({'maxpost': draft, 'team_id': 5}, state=mx.MaxPost.collecting)
        non_private = FakeMessage(42, text='https://youtu.be/abc123', chat_type='group')
        await mx.on_maxpost_text(non_private, state)
        self.assertEqual(state.data['maxpost']['links'], {})
        self.assertIsNotNone(state.state)

        outsider = FakeMessage(999, text='https://youtu.be/abc123')
        await mx.on_maxpost_text(outsider, state)
        self.assertIsNone(state.state)
        self.assertEqual(state.data, {'team_id': 5})
        self.assertIn('прав', outsider.answers[-1][0])

        db.add_editor(777, 'Ред', None)
        self.assertTrue(mx.can_publish(777))
        state2 = FakeState({'maxpost': draft, 'team_id': 9}, state=mx.MaxPost.collecting)
        db.remove_editor(777)
        msg_editor = FakeMessage(777, text='https://youtu.be/abc123')
        await mx.on_maxpost_text(msg_editor, state2)
        self.assertIsNone(state2.state)
        self.assertEqual(state2.data, {'team_id': 9})

        editor_input = FakeMessage(999, text='12345')
        estate = FakeState({'team_id': 3}, state=mx.EditorForm.waiting)
        await mx.on_editor_input(editor_input, estate)
        self.assertEqual(estate.data, {'team_id': 3})
        self.assertIn('Нет прав суперадмина', editor_input.answers[-1][0])

        cb = FakeCallback(42, 'mx:cancel')
        cstate = FakeState({'team_id': 31, 'maxpost': draft}, state=mx.MaxPost.collecting)
        with patch.object(mx, 'show_teams_screen', new=AsyncMock()):
            await mx.cb_maxpost_cancel(cb, cstate)
        self.assertEqual(cstate.data, {'team_id': 31})
        self.assertIsNone(cstate.state)

    async def test_max_preview_safe_lengths_and_tags(self):
        draft = mx.empty_draft()
        mx.max_apply(draft, ('&<' * 1000) + ' https://youtu.be/abc123')
        long_unknown = mx.max_unknown_note(['https://ex.example/?a=1&b=2&c=3'] * 30)

        photo_msg = FakeMessage(42)
        photo_msg.answer_photo = AsyncMock()
        draft['photo'] = 'file-id'
        await mx.max_preview(photo_msg, draft, long_unknown)
        caption = photo_msg.answer_photo.await_args.kwargs['caption']
        self.assertLessEqual(len(caption), 1024)
        self.assertEqual(caption.count('<b>'), caption.count('</b>'))
        self.assertFalse(caption.endswith('&') or '&' in caption.rsplit('…', 1)[-1][-4:])

        text_msg = FakeMessage(42)
        draft['photo'] = ''
        draft['text'] = 'т' * 9000
        await mx.max_preview(text_msg, draft, long_unknown)
        body = text_msg.answers[-1][0]
        self.assertLessEqual(len(body), 4096)
        self.assertEqual(body.count('<b>'), body.count('</b>'))

    async def test_cmd_maxchannel_uses_find_max_channel_not_blocked_by_configured_webhook(self):
        msg = FakeMessage(42)
        found = {'chat_id': -777, 'title': 'Канал'}
        with (
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx.mirror, 'webhook_mode', return_value=True),
            patch.object(mx.mirror, 'webhook_running', return_value=False),
            patch.object(mx.mirror, '_poll_running', True),
            patch.object(mx.mirror, 'find_max_channel', new=AsyncMock(return_value=found)) as finder,
        ):
            await mx.cmd_maxchannel(msg, CommandObject(command='maxchannel', args=''))
        finder.assert_awaited_once()
        self.assertEqual(db.get_app_setting('max_channel_id'), '-777')
        self.assertIn('-777', msg.answers[-1][0])

        msg2 = FakeMessage(42)
        with (
            patch.object(mx, 'MAX_BOT_TOKEN', 'tok'),
            patch.object(mx.mirror, 'webhook_mode', return_value=True),
            patch.object(mx.mirror, 'webhook_running', return_value=True),
            patch.object(mx.mirror, '_poll_running', False),
            patch.object(mx.mirror, 'find_max_channel', new=AsyncMock()) as finder,
        ):
            await mx.cmd_maxchannel(msg2, CommandObject(command='maxchannel', args=''))
        finder.assert_not_awaited()
        self.assertIn('В режиме вебхука', msg2.answers[-1][0])


if __name__ == '__main__':
    unittest.main()
