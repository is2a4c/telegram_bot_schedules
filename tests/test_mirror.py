import asyncio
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

from aiohttp import web
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp.test_utils import TestClient, TestServer

import db
import max_post
import mirror


class HtmlTests(unittest.TestCase):
    def test_keeps_supported_tags(self):
        source = '<b>Жирный</b> <i>курсив</i> <u>подчёркнутый</u>'
        self.assertEqual(mirror.tg_html_to_max(source), source)

    def test_strips_wrappers(self):
        source = (
            '<tg-emoji emoji-id="1">🔥</tg-emoji> '
            '<span class="tg-spoiler">секрет</span>'
        )
        self.assertEqual(mirror.tg_html_to_max(source), '🔥 секрет')

    def test_keeps_http_links_and_drops_mentions(self):
        text = '<a href="https://youtu.be/1">Смотреть</a>'
        self.assertEqual(mirror.tg_html_to_max(text), text)
        self.assertEqual(
            mirror.tg_html_to_max('<a href="tg://user?id=1">Имя</a>'), 'Имя'
        )

    def test_normalizes_strike_and_quote(self):
        self.assertEqual(
            mirror.tg_html_to_max('<strike>старое</strike>'),
            '<s>старое</s>',
        )
        self.assertEqual(
            mirror.tg_html_to_max('<blockquote expandable>цитата</blockquote>'),
            '<blockquote>цитата</blockquote>',
        )

    def test_drops_unknown_tags_but_keeps_text(self):
        self.assertEqual(
            mirror.tg_html_to_max('<h2>Заголовок</h2><br>дальше'),
            'Заголовокдальше',
        )


class MaxMarkupTests(unittest.TestCase):
    def test_strong(self):
        markup = [{'type': 'strong', 'from': 0, 'length': 5}]
        self.assertEqual(
            mirror.max_markup_to_html('Живой звук', markup),
            '<b>Живой</b> звук',
        )

    def test_nested(self):
        markup = [
            {'type': 'strong', 'from': 0, 'length': 10},
            {'type': 'emphasized', 'from': 0, 'length': 5},
        ]
        self.assertEqual(
            mirror.max_markup_to_html('Hello мир!', markup),
            '<b><i>Hello</i> мир!</b>',
        )

    def test_link_is_escaped(self):
        markup = [{'type': 'link', 'from': 0, 'length': 4,
                   'url': 'https://a?b=1&c=2'}]
        self.assertEqual(
            mirror.max_markup_to_html('сайт', markup),
            '<a href="https://a?b=1&amp;c=2">сайт</a>',
        )

    def test_offsets_are_utf16(self):
        # 🎵 занимает две единицы UTF-16, «музыка» начинается со смещения 3.
        markup = [{'type': 'strong', 'from': 3, 'length': 6}]
        self.assertEqual(
            mirror.max_markup_to_html('🎵 музыка', markup),
            '🎵 <b>музыка</b>',
        )

    def test_plain_text_is_escaped(self):
        self.assertEqual(
            mirror.max_markup_to_html('a < b', []),
            'a &lt; b',
        )

    def test_crossing_spans_degrade_to_plain(self):
        markup = [
            {'type': 'strong', 'from': 0, 'length': 10},
            {'type': 'emphasized', 'from': 5, 'length': 10},
        ]
        text = 'ABCDEFGHIJKLMNO'
        self.assertEqual(mirror.max_markup_to_html(text, markup), text)


class ChunkTests(unittest.TestCase):
    def test_splits_by_newline(self):
        chunks = mirror.split_chunks('первая\nвторая\nтретья', 10)
        self.assertEqual(chunks, ['первая', 'вторая', 'третья'])

    def test_hard_cut_when_no_breaks(self):
        chunks = mirror.split_chunks('abcdefghij', 4)
        self.assertEqual(''.join(chunks), 'abcdefghij')
        self.assertTrue(all(len(chunk) <= 4 for chunk in chunks))

    def test_empty_text(self):
        self.assertEqual(mirror.split_chunks('', 10), [''])

    def test_counts_utf16_units(self):
        chunks = mirror.split_chunks('🎵' * 3000, 4000)
        self.assertTrue(all(mirror._tg_len(chunk) <= 4000 for chunk in chunks))
        self.assertEqual(''.join(chunks), '🎵' * 3000)


class EchoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()
        mirror._recent.clear()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    def test_remembers_message(self):
        self.assertFalse(mirror.seen('max', '42'))
        mirror.ignore('max', '42')
        self.assertTrue(mirror.seen('max', '42'))
        self.assertFalse(mirror.seen('max', '43'))

    def test_empty_id_is_ignored(self):
        mirror.ignore('max', '')
        self.assertFalse(mirror.seen('max', ''))


class MediaTests(unittest.TestCase):
    def _message(self, **kwargs):
        base = dict(photo=None, video=None, animation=None, video_note=None,
                    audio=None, voice=None, document=None, sticker=None,
                    reply_markup=None)
        base.update(kwargs)
        return SimpleNamespace(**base)

    def test_photo_is_group_media(self):
        message = self._message(photo=[SimpleNamespace(file_id='small'),
                                       SimpleNamespace(file_id='big')])
        spec = mirror.tg_media_spec(message)
        self.assertEqual(spec['category'], 'group')
        self.assertEqual(spec['file_id'], 'big')
        self.assertEqual(spec['upload'], 'image')

    def test_document_is_solo(self):
        message = self._message(document=SimpleNamespace(
            file_id='doc', file_name='report.pdf', mime_type='application/pdf'))
        spec = mirror.tg_media_spec(message)
        self.assertEqual(spec['category'], 'solo')
        self.assertEqual(spec['upload'], 'file')

    def test_sticker_falls_back_to_file(self):
        message = self._message(sticker=SimpleNamespace(file_id='st'))
        spec = mirror.tg_media_spec(message)
        self.assertEqual(spec['upload'], 'image')
        self.assertEqual(spec['fallback'], 'file')

    def test_keyboard_keeps_only_links(self):
        message = self._message(reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='YouTube', url='https://youtu.be/1'),
            InlineKeyboardButton(text='Действие', callback_data='x'),
        ]]))
        attachment = mirror.tg_keyboard(message)
        buttons = attachment['payload']['buttons']
        self.assertEqual(buttons, [[{'type': 'link', 'text': 'YouTube',
                                     'url': 'https://youtu.be/1'}]])

    def test_max_keyboard(self):
        attachment = {'type': 'inline_keyboard', 'payload': {'buttons': [[
            {'type': 'link', 'text': 'Сайт', 'url': 'https://example.com'},
            {'type': 'callback', 'text': 'Кнопка', 'payload': 'x'},
        ]]}}
        markup = mirror.max_keyboard(attachment)
        self.assertIsNotNone(markup)
        self.assertEqual(markup.inline_keyboard[0][0].url, 'https://example.com')
        self.assertEqual(len(markup.inline_keyboard[0]), 1)


class PartsTests(unittest.TestCase):
    class Bot:
        async def download(self, file_id):
            return io.BytesIO(b'data')

    class Client:
        async def upload_media(self, data, kind, filename, content_type):
            return 'token-' + kind

    def _message(self, **kwargs):
        base = dict(message_id=1, media_group_id=None, text=None, caption=None,
                    html_text='', reply_markup=None, photo=None, video=None,
                    animation=None, video_note=None, audio=None, voice=None,
                    document=None, sticker=None, poll=None, dice=None,
                    venue=None, location=None, contact=None)
        base.update(kwargs)
        return SimpleNamespace(**base)

    def test_short_post_keeps_html(self):
        message = self._message(
            text='Привет', caption='Привет', html_text='<b>Привет</b>',
            photo=[SimpleNamespace(file_id='p')],
        )
        parts, use_html = asyncio.run(
            mirror._tg_parts(self.Bot(), self.Client(), [message])
        )
        self.assertTrue(use_html)
        self.assertEqual(parts[0]['text'], '<b>Привет</b>')
        self.assertEqual(parts[0]['attachments'][0]['type'], 'image')

    def test_long_post_degrades_to_plain_text(self):
        body = 'x' * 4100
        message = self._message(text=body, caption=body,
                                html_text='<b>' + body + '</b>')
        parts, use_html = asyncio.run(
            mirror._tg_parts(self.Bot(), self.Client(), [message])
        )
        self.assertFalse(use_html)
        self.assertGreater(len(parts), 1)
        self.assertNotIn('<b>', parts[0]['text'])

    def test_upload_fallback_changes_attachment_type(self):
        class Client:
            def __init__(self):
                self.calls = 0

            async def upload_media(self, data, kind, filename, content_type):
                self.calls += 1
                if self.calls == 1:
                    raise max_post.MaxError('no')
                return 'token'

        spec = {'upload': 'image', 'kind': 'image', 'fallback': 'file',
                'filename': 'sticker.webp', 'content_type': 'image/webp'}
        result = asyncio.run(mirror._upload_tg(Client(), spec, b'data'))
        self.assertEqual(result, {'type': 'file', 'payload': {'token': 'token'}})

    def test_file_and_keyboard_are_separate_messages(self):
        message = self._message(
            text='Документ', caption='Документ', html_text='Документ',
            document=SimpleNamespace(file_id='d', file_name='a.pdf',
                                     mime_type='application/pdf'),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='Сайт', url='https://example.com'),
            ]]),
        )
        parts, _use_html = asyncio.run(
            mirror._tg_parts(self.Bot(), self.Client(), [message])
        )
        self.assertEqual([a['type'] for a in parts[0]['attachments']], ['file'])
        self.assertEqual([a['type'] for a in parts[1]['attachments']],
                         ['inline_keyboard'])
        self.assertEqual(parts[0]['text'], 'Документ')

    def test_album_caption_from_any_item(self):
        first = self._message(message_id=1,
                              photo=[SimpleNamespace(file_id='a')])
        second = self._message(message_id=2, text='Подпись',
                               caption='Подпись', html_text='Подпись',
                               photo=[SimpleNamespace(file_id='b')])
        parts, use_html = asyncio.run(
            mirror._tg_parts(self.Bot(), self.Client(), [first, second])
        )
        self.assertTrue(use_html)
        self.assertEqual(parts[0]['text'], 'Подпись')
        self.assertEqual(len(parts[0]['attachments']), 2)


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(
            db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db')
        )
        self.path_patch.start()
        db.init()

    def tearDown(self):
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_accepts_single_update_after_sync_processing(self):
        bot = object()
        with patch.object(mirror, 'handle_max_update', new=AsyncMock()) as handler:
            app = mirror.make_webhook_app(bot, secret='s3cret')
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    '/max/webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 's3cret'})
                body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertEqual(body, {'success': True})
        handler.assert_awaited_once_with(bot, {'update_type': 'message_created'})

    async def test_returns_500_when_processing_fails(self):
        with patch.object(mirror, 'handle_max_update', new=AsyncMock(side_effect=RuntimeError('db down'))):
            app = mirror.make_webhook_app(object(), secret='s3cret')
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    '/max/webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 's3cret'})
                body = await response.json()
        self.assertEqual(response.status, 500)
        self.assertFalse(body['success'])

    async def test_rejects_wrong_secret(self):
        with patch.object(mirror, 'handle_max_update', new=AsyncMock()) as handler:
            app = mirror.make_webhook_app(object(), secret='s3cret')
            async with TestClient(TestServer(app)) as client:
                bad = await client.post(
                    '/max/webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 'wrong'})
                non_ascii = await client.post(
                    '/max/webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 'sécrét'})
                good = await client.post(
                    '/max/webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 's3cret'})
        self.assertEqual(bad.status, 403)
        self.assertEqual(non_ascii.status, 403)
        self.assertEqual(good.status, 200)
        self.assertEqual(handler.await_count, 1)

    async def test_custom_path_is_routed(self):
        with patch.object(mirror, 'WEBHOOK_PATH', '/mro_bot_webhook'), \
                patch.object(mirror, 'handle_max_update', new=AsyncMock()) as handler:
            app = mirror.make_webhook_app(object(), secret='s3cret')
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    '/mro_bot_webhook', json={'update_type': 'message_created'},
                    headers={'X-Max-Bot-Api-Secret': 's3cret'})
        self.assertEqual(response.status, 200)
        self.assertEqual(handler.await_count, 1)

    async def test_bad_json_is_rejected(self):
        with patch.object(mirror, 'handle_max_update', new=AsyncMock()) as handler:
            app = mirror.make_webhook_app(object(), secret='s3cret')
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    '/max/webhook', data=b'not json',
                    headers={'X-Max-Bot-Api-Secret': 's3cret'})
        self.assertEqual(response.status, 400)
        handler.assert_not_awaited()


class SubscriptionClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_lifecycle(self):
        calls = []

        async def handler(request):
            body = await request.json() if request.can_read_body else None
            calls.append((request.method, request.path,
                          dict(request.query), body,
                          request.headers.get('Authorization')))
            if request.method == 'GET':
                return web.json_response(
                    {'subscriptions': [{'url': 'https://old.example/hook'}]})
            return web.json_response({'success': True})

        app = web.Application()
        app.router.add_route('*', '/subscriptions', handler)
        async with TestClient(TestServer(app)) as client:
            api = str(client.make_url('')).rstrip('/')
            max_client = max_post.MaxClient('token', api)
            subscriptions = await max_client.subscriptions()
            await max_client.subscribe('https://new.example/max/webhook',
                                       's3cret', ['message_created'])
            await max_client.unsubscribe('https://old.example/hook')

        self.assertEqual(subscriptions, [{'url': 'https://old.example/hook'}])
        self.assertEqual(calls[0][0], 'GET')
        self.assertEqual(calls[1][0], 'POST')
        self.assertEqual(calls[1][3], {
            'url': 'https://new.example/max/webhook',
            'secret': 's3cret',
            'update_types': ['message_created'],
        })
        self.assertEqual(calls[2][0], 'DELETE')
        self.assertEqual(calls[2][2], {'url': 'https://old.example/hook'})
        for call in calls:
            self.assertEqual(call[4], 'token')


class WebhookConfigTests(unittest.TestCase):
    def check(self, url, secret='s3cret'):
        with patch.object(mirror, 'MAX_WEBHOOK_URL', url), \
                patch.object(mirror, 'MAX_WEBHOOK_SECRET', secret):
            return mirror.webhook_problem()

    def test_valid_url(self):
        self.assertEqual(
            self.check('https://bot.example.com/max/webhook'), '',
        )

    def test_requires_https(self):
        self.assertIn('https', self.check('http://bot.example.com/max/webhook'))

    def test_rejects_port(self):
        self.assertIn('порт', self.check('https://bot.example.com:443/max/webhook'))

    def test_requires_known_path(self):
        self.assertIn('/max/webhook', self.check('https://bot.example.com/hook'))

    def test_requires_secret(self):
        problem = self.check('https://bot.example.com/max/webhook', secret='')
        self.assertIn('MAX_WEBHOOK_SECRET', problem)
        with patch.object(mirror, 'MAX_WEBHOOK_URL', 'https://bot.example.com/max/webhook'), \
                patch.object(mirror, 'MAX_WEBHOOK_SECRET', ''), \
                patch.object(mirror, 'MAX_BOT_TOKEN', 'token'):
            self.assertFalse(mirror.webhook_mode())
            self.assertFalse(mirror.webhook_running())

    def test_custom_path(self):
        with patch.object(mirror, 'WEBHOOK_PATH', '/mro_bot_webhook'), \
                patch.object(mirror, 'MAX_WEBHOOK_SECRET', 's3cret'):
            with patch.object(mirror, 'MAX_WEBHOOK_URL',
                              'https://bot.example.com/mro_bot_webhook'):
                self.assertEqual(mirror.webhook_problem(), '')


class WebhookPayloadTests(unittest.TestCase):
    def test_single_update(self):
        update = {'update_type': 'message_created'}
        self.assertEqual(mirror._extract_updates(update), [update])

    def test_wrapped_list(self):
        updates = [{'update_type': 'message_created'}]
        self.assertEqual(mirror._extract_updates({'updates': updates}), updates)

    def test_bare_list(self):
        updates = [{'update_type': 'message_created'}]
        self.assertEqual(mirror._extract_updates(updates), updates)

    def test_invalid(self):
        self.assertEqual(mirror._extract_updates('text'), [])


if __name__ == '__main__':
    unittest.main()
