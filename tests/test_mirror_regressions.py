import asyncio
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage

import assignments
import db
import max_post
import mirror


def _send_response(mid='mx-1'):
    return {'success': True, 'message': {'body': {'mid': mid}}}


def _bad_request(text="Bad Request: can't parse entities"):
    return TelegramBadRequest(method=SendMessage(chat_id=1, text='x'), message=text)


class MirrorBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        self.token_patch = patch.object(mirror, 'MAX_BOT_TOKEN', 'test-max-token')
        self.token_patch.start()
        db.init()
        db.set_app_setting('mirror_enabled', '1')
        db.set_app_setting('max_channel_id', 'max-chan')
        db.set_app_setting('tg_post_chat_id', '-100500')
        mirror._recent.clear()
        mirror._inflight.clear()
        mirror._channel_waiters.clear()
        mirror._last_cleanup = time.time()
        mirror._poll_running = False
        mirror._poll_task = None

    def tearDown(self):
        for task in list(mirror._bg_tasks):
            task.cancel()
        mirror._bg_tasks.clear()
        mirror._album_tasks.clear()
        mirror._albums.clear()
        mirror._channel_waiters.clear()
        self.token_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()


class DeliveryTests(MirrorBase):
    def _tg_msg(self, message_id=1, text='Привет', **kwargs):
        base = dict(
            message_id=message_id, chat_id=-100500,
            chat=SimpleNamespace(id=-100500, username=None),
            text=text, caption=text, html_text=text or '', media_group_id=None,
            reply_markup=None, photo=None, video=None, animation=None,
            video_note=None, audio=None, voice=None, document=None, sticker=None,
            poll=None, dice=None, venue=None, location=None, contact=None,
            reply_to_message=None, from_user=None,
        )
        base.update(kwargs)
        return SimpleNamespace(**base)

    async def test_tg_keys_include_chat_id(self):
        client_mock = MagicMock()
        client_mock.send = AsyncMock(return_value=_send_response('mx-key'))
        client_mock.upload_media = AsyncMock(return_value='tok')
        with patch.object(mirror.max_post, 'MaxClient', return_value=client_mock):
            ok = await mirror.tg_posts_to_max(object(), [self._tg_msg(message_id=77)])
        self.assertTrue(ok)
        self.assertTrue(db.mirror_known('tg', '-100500:77'))
        self.assertFalse(db.mirror_known('tg', '77'))

    async def test_schedule_posts_not_duplicated_by_mirror(self):
        team_id = db.create_team('Тест')
        sid = db.create_schedule(team_id, '2027-01-01')
        db.add_published_post(sid, 'tg', '-100500', '42')
        msg = self._tg_msg(message_id=42)
        with patch.object(mirror.max_post, 'MaxClient') as cls:
            self.assertTrue(await mirror.tg_posts_to_max(object(), [msg]))
            cls.assert_not_called()
        with patch.object(mirror, 'tg_posts_to_max', new=AsyncMock()) as send_mock:
            await mirror.on_tg_post(object(), msg)
            send_mock.assert_not_awaited()

    async def test_partial_delivery_not_marked_done_and_retries(self):
        long_text = 'слово ' * 900  # ~5400 символов -> минимум 2 части
        msg = self._tg_msg(message_id=11, text=long_text)
        client_mock = MagicMock()
        calls = {'part1': 0, 'part2': 0}

        async def fake_send(chat_id, body):
            idx = fake_send.n
            fake_send.n += 1
            if idx == 0:
                calls['part1'] += 1
                return _send_response('mx-p1')
            calls['part2'] += 1
            if calls['part2'] <= 2:
                raise max_post.MaxError('HTTP 502', status=502)
            return _send_response('mx-p2')
        fake_send.n = 0
        client_mock.send = AsyncMock(side_effect=fake_send)
        with (
            patch.object(mirror.max_post, 'MaxClient', return_value=client_mock),
            patch.object(mirror, 'PART_RETRY_DELAYS', (0, 0)),
        ):
            ok = await mirror.tg_posts_to_max(object(), [msg])
        self.assertTrue(ok)
        self.assertEqual(calls['part1'], 1)
        self.assertEqual(calls['part2'], 3)
        self.assertTrue(db.mirror_known('tg', '-100500:11'))

    async def test_failed_part_leaves_tg_post_unignored(self):
        long_text = 'слово ' * 900
        msg = self._tg_msg(message_id=12, text=long_text)
        client_mock = MagicMock()
        state = {'part2_calls': 0, 'count': 0}

        async def fake_send(chat_id, body):
            idx = state['count']
            state['count'] += 1
            if idx == 0:
                return _send_response('mx-a')
            state['part2_calls'] += 1
            raise max_post.MaxError('HTTP 500', status=500)

        client_mock.send = AsyncMock(side_effect=fake_send)
        with (
            patch.object(mirror.max_post, 'MaxClient', return_value=client_mock),
            patch.object(mirror, 'PART_RETRY_DELAYS', (0, 0)),
        ):
            ok = await mirror.tg_posts_to_max(object(), [msg])
        self.assertFalse(ok)
        self.assertEqual(state['part2_calls'], 3)
        self.assertFalse(db.mirror_known('tg', '-100500:12'))

    async def test_keyboard_rows_capped_and_400_fallback_puts_urls_in_text(self):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        row = [InlineKeyboardButton(text=f'L{i}', url=f'https://example.com/{i}') for i in range(7)]
        msg = self._tg_msg(reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))
        kb = mirror.tg_keyboard(msg)
        buttons = kb['payload']['buttons']
        self.assertTrue(all(1 <= len(r) <= 3 for r in buttons))
        self.assertEqual(sum(len(r) for r in buttons), 7)

        big_rows = [[InlineKeyboardButton(text=f'B{i}{j}', url=f'https://e.co/{i}{j}')
                      for j in range(3)] for i in range(40)]
        big_kb = mirror.tg_keyboard(self._tg_msg(reply_markup=InlineKeyboardMarkup(inline_keyboard=big_rows)))
        self.assertEqual(len(big_kb['payload']['buttons']), 30)

        small_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='Смотреть', url='https://example.com/live'),
        ]])
        post = self._tg_msg(message_id=13, reply_markup=small_kb)
        bodies = []

        async def fake_send(chat_id, body):
            bodies.append(body)
            if 'attachments' in body:
                raise max_post.MaxError('HTTP 400', status=400)
            return _send_response('mx-no-kb')

        client_mock = MagicMock()
        client_mock.send = AsyncMock(side_effect=fake_send)
        with (
            patch.object(mirror.max_post, 'MaxClient', return_value=client_mock),
            patch.object(mirror, 'PART_RETRY_DELAYS', (0,)),
        ):
            ok = await mirror.tg_posts_to_max(object(), [post])
        self.assertTrue(ok)
        self.assertTrue(any('https://example.com/live' in b.get('text', '')
                            and 'attachments' not in b for b in bodies))

    async def test_inflight_waits_and_mirror_map_prevents_echo(self):
        release = asyncio.Event()
        client_mock = MagicMock()

        async def slow_send(chat_id, body):
            await release.wait()
            return _send_response('mx-own')

        client_mock.send = AsyncMock(side_effect=slow_send)
        send_task = asyncio.create_task(
            mirror._send_max_tracked(client_mock, 'max-chan', {'text': 'привет'})
        )
        await asyncio.sleep(0.05)
        self.assertEqual(mirror._inflight.get('max-chan'), 1)

        update = {
            'update_type': 'message_created',
            'message': {
                'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                'body': {'mid': 'mx-own', 'text': 'привет'},
            },
        }
        with patch.object(mirror, 'max_message_to_tg', new=AsyncMock()) as mirror_tg:
            upd_task = asyncio.create_task(mirror.handle_max_update(object(), update))
            await asyncio.sleep(0.15)
            mirror_tg.assert_not_awaited()
            release.set()
            await asyncio.wait_for(send_task, timeout=2)
            await asyncio.wait_for(upd_task, timeout=2)
            mirror_tg.assert_not_awaited()
        self.assertNotIn('max-chan', mirror._inflight)
        self.assertTrue(mirror.seen('max', 'mx-own'))

    def test_markup_same_target_tag_merged_and_balanced(self):
        text = 'hello world'
        markup = [
            {'type': 'strong', 'from': 0, 'length': 5},
            {'type': 'heading', 'from': 0, 'length': 5},
        ]
        self.assertEqual(mirror.max_markup_to_html(text, markup), '<b>hello</b> world')

        nested = [
            {'type': 'strong', 'from': 0, 'length': 11},
            {'type': 'heading', 'from': 0, 'length': 5},
        ]
        result = mirror.max_markup_to_html(text, nested)
        self.assertEqual(result, '<b>hello world</b>')

    async def test_html_fallback_uses_plain_text_not_html_source(self):
        bot_mock = MagicMock()
        bot_mock.send_message = AsyncMock(side_effect=[
            _bad_request(),
            SimpleNamespace(message_id=10, chat=SimpleNamespace(id=-100500)),
        ])
        sent = await mirror._send_text(bot_mock, -100500, '<b>Жирный</b> &amp;', 'Жирный &', source_mid='m')
        self.assertEqual(len(sent), 1)
        second = bot_mock.send_message.await_args_list[1]
        self.assertEqual(second.args[1], 'Жирный &')
        self.assertIsNone(second.kwargs.get('parse_mode'))
        self.assertNotIn('<b>', second.args[1])

    async def test_media_caption_html_fallback_and_retry_after(self):
        bot_mock = MagicMock()
        bot_mock.send_photo = AsyncMock(side_effect=[
            _bad_request(),
            SimpleNamespace(message_id=11, chat=SimpleNamespace(id=-100500)),
        ])
        file = mirror.BufferedInputFile(b'img', 'a.jpg')
        item = await mirror._tg_send_media(bot_mock.send_photo, -100500, file, '<b>подпись</b>', 'подпись')
        self.assertEqual(item.message_id, 11)
        second = bot_mock.send_photo.await_args_list[1]
        self.assertEqual(second.kwargs['caption'], 'подпись')
        self.assertIsNone(second.kwargs['parse_mode'])

        real_sleep = asyncio.sleep
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        bot_mock.send_message = AsyncMock(side_effect=[
            TelegramRetryAfter(method=SendMessage(chat_id=1, text='x'), message='flood', retry_after=3),
            SimpleNamespace(message_id=12, chat=SimpleNamespace(id=-100500)),
        ])
        with patch('asyncio.sleep', new=fake_sleep):
            await mirror._send_text(bot_mock, -100500, 'hi', 'hi')
        self.assertIn(3.5, sleeps)

    async def test_forward_reply_sticker_caption_and_location_degradation(self):
        sent_texts = []
        bot_mock = MagicMock()

        async def record_msg(chat_id, text, **kwargs):
            sent_texts.append(text)
            return SimpleNamespace(message_id=len(sent_texts), chat=SimpleNamespace(id=chat_id))

        bot_mock.send_message = AsyncMock(side_effect=record_msg)
        async def record_photo(chat_id, file, **kwargs):
            if kwargs.get('caption'):
                sent_texts.append(kwargs['caption'])
            return SimpleNamespace(message_id=50, chat=SimpleNamespace(id=chat_id))

        bot_mock.send_photo = AsyncMock(side_effect=record_photo)
        bot_mock.send_sticker = AsyncMock(return_value=SimpleNamespace(message_id=51, chat=SimpleNamespace(id=-100500)))
        bot_mock.send_location = AsyncMock(side_effect=RuntimeError('bad location'))

        forward_msg = {
            'body': {'mid': 'f1', 'text': 'мой комментарий', 'attachments': []},
            'link': {
                'type': 'forward',
                'message': {
                    'text': 'оригинальный пост',
                    'attachments': [{'type': 'image', 'payload': {'url': 'https://img.example/1.jpg'}}],
                },
            },
        }
        sticker_msg = {
            'body': {
                'mid': 's1', 'text': 'подпись к стикеру',
                'attachments': [
                    {'type': 'sticker', 'payload': {'url': 'https://img.example/s.webp'}},
                    {'type': 'location', 'latitude': 55.75, 'longitude': 37.61},
                ],
            },
        }
        reply_msg = {
            'body': {'mid': 'r1', 'text': 'мой ответ', 'attachments': []},
            'link': {'type': 'reply', 'message': {'text': 'исходная реплика\nвторая строка'}},
        }
        with patch.object(mirror, '_fetch', new=AsyncMock(return_value=b'data')):
            for item in (forward_msg, sticker_msg, reply_msg):
                self.assertTrue(await mirror.max_message_to_tg(bot_mock, item))

        joined = '\n'.join(sent_texts)
        self.assertIn('мой комментарий', joined)
        self.assertIn('оригинальный пост', joined)
        self.assertIn('подпись к стикеру', joined)
        self.assertIn('В ответ на: исходная реплика', joined)
        self.assertIn('мой ответ', joined)
        bot_mock.send_sticker.assert_awaited_once()
        self.assertTrue(any('55.75' in t for t in sent_texts))
        self.assertTrue(db.mirror_known('max', 's1'))

    async def test_max_failed_text_delivery_not_marked_ignored_or_in(self):
        msg = {
            'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
            'body': {'mid': 'fail-mid', 'text': 'важный текст', 'attachments': []},
            'update_type': 'message_created',
        }
        bot_mock = MagicMock()
        bot_mock.send_message = AsyncMock(side_effect=RuntimeError('tg down'))
        with patch.object(mirror.max_post, 'MaxClient'):
            await mirror.handle_max_update(bot_mock, msg)
        self.assertFalse(db.mirror_known('max', 'fail-mid'))
        self.assertFalse(db.mirror_known('max_in', 'fail-mid'))

    async def test_max_in_dedup_after_successful_mirror(self):
        update = {
            'update_type': 'message_created',
            'message': {
                'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                'body': {'mid': 'm-dup', 'text': 'пост'},
            },
        }
        with patch.object(mirror, 'max_message_to_tg', new=AsyncMock(return_value=True)) as send_tg:
            await mirror.handle_max_update(object(), update)
            await mirror.handle_max_update(object(), update)
        self.assertEqual(send_tg.await_count, 1)
        self.assertTrue(db.mirror_known('max_in', 'm-dup'))

    async def test_reply_to_message_quote_in_tg_to_max(self):
        msg = self._tg_msg(
            message_id=14, text='согласен',
            reply_to_message=SimpleNamespace(text='Начинаем в 19:00\nне опоздать', caption=None),
        )
        parts, _ = await mirror._tg_parts(object(), MagicMock(), [msg])
        self.assertIn('В ответ на: Начинаем в 19:00', parts[0]['text'])


class FetchAndAlbumTests(MirrorBase):
    async def test_fetch_streaming_limit_interrupts_before_full_download(self):
        async def stream_handler(request):
            resp = web.StreamResponse()
            await resp.prepare(request)
            for i in range(10):
                chunk = bytes([65 + i]) * 40
                await resp.write(chunk)
            return resp

        async def len_handler(request):
            return web.Response(body=b'x' * 150, headers={'Content-Length': '150'})

        app = web.Application()
        app.router.add_get('/stream', stream_handler)
        app.router.add_get('/len', len_handler)
        with patch.object(mirror, '_check_fetch_host', new=AsyncMock()), \
                patch.object(mirror, 'TG_UPLOAD_LIMIT', 100):
            async with TestClient(TestServer(app)) as client:
                base = str(client.make_url(''))
                with self.assertRaises(max_post.MaxError):
                    await mirror._fetch(base + '/stream')
                with self.assertRaises(max_post.MaxError):
                    await mirror._fetch(base + '/len')

    async def test_ssrf_blocks_private_schemes_and_redirect_hops(self):
        for url in (
            'http://127.0.0.1/hook', 'http://10.1.2.3/a', 'http://192.168.1.1/a',
            'http://169.254.169.254/latest/meta-data', 'http://[::1]/a',
            'file:///etc/passwd', 'ftp://example.com/x',
        ):
            with self.assertRaises(max_post.MaxError, msg=url):
                await mirror._check_fetch_host(url)

        loop = asyncio.get_running_loop()
        orig_getaddrinfo = loop.getaddrinfo

        async def fake_gai_private(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.10.0.5', 443))]

        async def fake_gai_public(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))]

        try:
            loop.getaddrinfo = fake_gai_private
            with self.assertRaises(max_post.MaxError):
                await mirror._check_fetch_host('https://evil.example/a')
            loop.getaddrinfo = fake_gai_public
            await mirror._check_fetch_host('https://public.example/a')
        finally:
            loop.getaddrinfo = orig_getaddrinfo

        hits = []

        async def redirector(request):
            return web.Response(status=302, headers={'Location': '/private-target'})

        async def target(request):
            hits.append(1)
            return web.Response(body=b'secret')

        app = web.Application()
        app.router.add_get('/r', redirector)
        app.router.add_get('/private-target', target)

        with patch.object(mirror, '_check_fetch_host',
                          side_effect=[None, max_post.MaxError('blocked hop')]):
            async with TestClient(TestServer(app)) as client:
                with self.assertRaises(max_post.MaxError):
                    await mirror._fetch(str(client.make_url('/r')))
        self.assertEqual(hits, [])

    async def test_fetch_streams_ok_under_limit(self):
        async def ok_handler(request):
            return web.json_response({'ok': 1})

        app = web.Application()
        app.router.add_get('/ok', ok_handler)
        with patch.object(mirror, '_check_fetch_host', new=AsyncMock()):
            async with TestClient(TestServer(app)) as client:
                data = await mirror._fetch(str(client.make_url('/ok')))
        self.assertIn(b'"ok"', data)

    async def test_album_sliding_debounce_and_task_cleanup(self):
        db.set_app_setting('mirror_enabled', '1')
        sent_batches = []

        async def fake_send_to_max(bot, messages):
            sent_batches.append([m.message_id for m in messages])
            return True

        bot_mock = SimpleNamespace(id=999)
        m2 = SimpleNamespace(
            message_id=2, chat=SimpleNamespace(id=-100500, username=None),
            media_group_id='g1', from_user=SimpleNamespace(id=555),
        )
        m1 = SimpleNamespace(
            message_id=1, chat=SimpleNamespace(id=-100500, username=None),
            media_group_id='g1', from_user=SimpleNamespace(id=555),
        )
        with patch.object(mirror, 'tg_posts_to_max', side_effect=fake_send_to_max), \
                patch.object(mirror, 'ALBUM_DEBOUNCE', 0.25):
            await mirror.on_tg_post(bot_mock, m2)
            await asyncio.sleep(0.15)
            await mirror.on_tg_post(bot_mock, m1)
            await asyncio.sleep(0.45)
        self.assertEqual(sent_batches, [[1, 2]])
        self.assertEqual(mirror._album_tasks, {})

    async def test_spawn_strong_refs_and_shutdown_idempotent(self):
        started = asyncio.Event()

        async def endless():
            started.set()
            await asyncio.Event().wait()

        task = mirror._spawn(endless())
        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertIn(task, mirror._bg_tasks)
        await mirror.shutdown()
        await mirror.shutdown()
        self.assertTrue(task.cancelled() or task.done())
        self.assertEqual(mirror._bg_tasks, set())

    def test_mirror_cleanup_once_a_day(self):
        with patch.object(db, 'mirror_cleanup') as cleanup:
            mirror._last_cleanup = 0
            mirror._maybe_cleanup()
            mirror._maybe_cleanup()
            cleanup.assert_called_once_with(90)


class CallbackTests(MirrorBase):
    async def test_join_clean_callback_dedup_bad_payload_and_no_edit(self):
        client_mock = MagicMock()
        client_mock.answer_callback = AsyncMock(return_value={'success': True})
        client_mock.edit_message = AsyncMock()
        handler = AsyncMock(return_value=('Ты записан!', None))

        update = {
            'update_type': 'message_callback',
            'callback': {
                'callback_id': 'cb-1',
                'payload': 'pub:join:33',
                'user': {'user_id': 555, 'username': 'ivan', 'first_name': 'Иван', 'last_name': 'Петров'},
            },
            'message': {
                'body': {'mid': 'mid-10'},
                'recipient': {'chat_id': -777},
            },
        }
        with patch.object(assignments, 'prepare_schedule_callback', handler, create=True), \
                patch.object(assignments, 'run_volunteer_plan', new=AsyncMock(), create=True):
            # Зеркало выключено — кнопки расписания всё равно обязаны работать.
            db.set_app_setting('mirror_enabled', '0')
            await mirror.handle_max_update(object(), update, client=client_mock)
            await mirror.handle_max_update(object(), update, client=client_mock)
            self.assertEqual(handler.await_count, 1)
            args, kwargs = handler.await_args
            self.assertEqual(args, ('join', 33))
            self.assertEqual(kwargs, {
                'platform': 'max', 'username': 'ivan', 'full_name': 'Иван Петров',
                'chat_id': '-777', 'message_id': 'mid-10', 'max_user_id': '555',
            })
            client_mock.answer_callback.assert_awaited_once_with('cb-1', 'Ты записан!')
            client_mock.edit_message.assert_not_awaited()
            self.assertTrue(db.mirror_known('max_cb', 'cb-1'))

            bad = {
                'update_type': 'message_callback',
                'callback': {'callback_id': 'cb-bad', 'payload': 'pub:clean:abc', 'user': {}},
                'message': {},
            }
            await mirror.handle_max_update(object(), bad, client=client_mock)
            client_mock.answer_callback.assert_awaited_with('cb-bad', 'Некорректная кнопка')
            self.assertEqual(handler.await_count, 1)
            self.assertTrue(db.mirror_known('max_cb', 'cb-bad'))

    async def test_clean_callback_calls_clean_action(self):
        client_mock = MagicMock()
        client_mock.answer_callback = AsyncMock(return_value={'success': True})
        handler = AsyncMock(return_value=('Убрал', None))
        update = {
            'update_type': 'message_callback',
            'callback': {
                'callback_id': 'cb-cl', 'payload': 'pub:clean:7',
                'user': {'user_id': 777, 'username': 'u'},
            },
        }
        with patch.object(assignments, 'prepare_schedule_callback', handler, create=True), \
                patch.object(assignments, 'run_volunteer_plan', new=AsyncMock(), create=True):
            await mirror.handle_max_update(object(), update, client=client_mock)
        self.assertEqual(handler.await_args.args, ('clean', 7))
        self.assertEqual(handler.await_args.kwargs['username'], 'u')
        self.assertEqual(handler.await_args.kwargs['full_name'], 'u')
        self.assertEqual(handler.await_args.kwargs['max_user_id'], '777')
        client_mock.answer_callback.assert_awaited_once_with('cb-cl', 'Убрал')

    async def test_webhook_retries_after_partial_success_dedup(self):
        db.set_app_setting('mirror_enabled', '1')
        sent_once = 0

        async def flaky_once(bot, message):
            nonlocal sent_once
            sent_once += 1
            if sent_once == 1:
                raise RuntimeError('tg transient')
            return True

        update = {
            'update_type': 'message_created',
            'message': {
                'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                'body': {'mid': 'mid-web-retry', 'text': 'пост'},
            },
        }
        app = mirror.make_webhook_app(object(), secret='s')
        with patch.object(mirror, 'max_message_to_tg', side_effect=flaky_once):
            async with TestClient(TestServer(app)) as client:
                r1 = await client.post('/max/webhook', json=update,
                                       headers={'X-Max-Bot-Api-Secret': 's'})
                r2 = await client.post('/max/webhook', json=update,
                                       headers={'X-Max-Bot-Api-Secret': 's'})
                r3 = await client.post('/max/webhook', json=update,
                                       headers={'X-Max-Bot-Api-Secret': 's'})
        self.assertEqual(r1.status, 500)
        self.assertEqual(r2.status, 200)
        self.assertEqual(r3.status, 200)
        self.assertEqual(sent_once, 2)


class PollAndDiscoveryTests(MirrorBase):
    def _mock_client_cls(self, client_mock):
        patcher = patch.object(mirror.max_post, 'MaxClient', return_value=client_mock)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_poll_max_keeps_marker_on_failed_batch_and_clean_cancel(self):
        db.set_app_setting('max_poll_marker', '100')
        client_mock = MagicMock()
        client_mock.subscriptions = AsyncMock(return_value=[])
        update_calls = []
        stop_block = asyncio.Event()

        async def fake_updates(marker, timeout=30, types=None):
            update_calls.append((marker, timeout, types))
            if len(update_calls) == 1:
                return ([{'update_type': 'message_created', 'tag': 'ok'},
                         {'update_type': 'message_created', 'tag': 'bad'}], '200')
            await stop_block.wait()

        client_mock.updates = AsyncMock(side_effect=fake_updates)
        self._mock_client_cls(client_mock)
        handled = {'ok': 0, 'bad': 0}

        async def fake_handle(bot, update):
            if update['tag'] == 'bad':
                handled['bad'] += 1
                raise RuntimeError('tg unavailable')
            handled['ok'] += 1

        with patch.object(mirror, 'handle_max_update', side_effect=fake_handle), \
                patch.object(mirror, 'UPDATE_RETRY_DELAYS', (0, 0)), \
                patch.object(mirror, 'MAX_BOT_TOKEN', 'tok'):
            task = asyncio.create_task(mirror.poll_max(object()))
            deadline = time.monotonic() + 2
            while len(update_calls) < 2 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(db.get_app_setting('max_poll_marker'), '100')
            self.assertEqual(handled['ok'], 1)
            self.assertEqual(handled['bad'], 3)
            self.assertEqual(update_calls[1][0], '100')
            self.assertTrue(mirror._poll_running)
            self.assertTrue(mirror._poll_running and task is mirror._poll_task)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(mirror._poll_running)
            self.assertIsNone(mirror._poll_task)

    async def test_poll_max_advances_and_persists_marker_on_success(self):
        db.set_app_setting('max_poll_marker', '100')
        client_mock = MagicMock()
        client_mock.subscriptions = AsyncMock(return_value=[])
        block = asyncio.Event()
        calls = 0

        async def fake_updates(marker, timeout=30, types=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ([{'update_type': 'message_created', 'tag': 'one'}], 150)
            await block.wait()

        client_mock.updates = AsyncMock(side_effect=fake_updates)
        self._mock_client_cls(client_mock)
        with patch.object(mirror, 'handle_max_update', new=AsyncMock()), \
                patch.object(mirror, 'MAX_BOT_TOKEN', 'tok'):
            task = asyncio.create_task(mirror.poll_max(object()))
            deadline = time.monotonic() + 2
            while db.get_app_setting('max_poll_marker') != '150' and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertEqual(db.get_app_setting('max_poll_marker'), '150')
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(mirror._poll_running)

    async def test_initial_drain_not_limited_to_50_pages(self):
        client_mock = MagicMock()
        client_mock.subscriptions = AsyncMock(return_value=[])
        block = asyncio.Event()
        drain_pages = 0
        saw_normal_poll = False

        async def fake_updates(marker, timeout=30, types=None):
            nonlocal drain_pages, saw_normal_poll
            if timeout == 0:
                page = int(marker) if marker is not None else 0
                if page < 60:
                    drain_pages += 1
                    return ([{'update_type': 'noise', 'page': page}], str(page + 1))
                return ([], str(page))
            saw_normal_poll = True
            await block.wait()

        client_mock.updates = AsyncMock(side_effect=fake_updates)
        self._mock_client_cls(client_mock)
        with patch.object(mirror, 'handle_max_update', new=AsyncMock()) as handle_mock, \
                patch.object(mirror, 'MAX_BOT_TOKEN', 'tok'):
            task = asyncio.create_task(mirror.poll_max(object()))
            deadline = time.monotonic() + 2
            while not saw_normal_poll and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            self.assertTrue(saw_normal_poll)
            self.assertEqual(drain_pages, 60)
            self.assertEqual(db.get_app_setting('max_poll_marker'), '60')
            handle_mock.assert_not_awaited()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_poll_max_429_backoff_uses_retry_after(self):
        db.set_app_setting('max_poll_marker', '10')
        client_mock = MagicMock()
        client_mock.subscriptions = AsyncMock(return_value=[])
        block = asyncio.Event()
        calls = 0

        async def fake_updates(marker, timeout=30, types=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise max_post.MaxError('too many', status=429, retry_after=23)
            await block.wait()

        client_mock.updates = AsyncMock(side_effect=fake_updates)
        self._mock_client_cls(client_mock)
        real_sleep = asyncio.sleep
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        with patch.object(mirror, 'MAX_BOT_TOKEN', 'tok'), patch('asyncio.sleep', new=fake_sleep):
            task = asyncio.create_task(mirror.poll_max(object()))
            deadline = time.monotonic() + 2
            while calls < 2 and time.monotonic() < deadline:
                await real_sleep(0.01)
            self.assertGreaterEqual(calls, 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(any(s >= 23 for s in sleeps), sleeps)

    async def test_bot_added_wakes_find_max_channel_under_poll(self):
        waiter_task = None
        with patch.object(mirror, '_poll_running', True), \
                patch.object(mirror.config, 'ADMINS', {4242}):
            waiter_task = asyncio.create_task(mirror.find_max_channel(timeout=2))
            await asyncio.sleep(0.02)
            self.assertEqual(len(mirror._channel_waiters), 1)
            db.set_app_setting('mirror_enabled', '0')
            await mirror.handle_max_update(object(), {
                'update_type': 'bot_added', 'chat_id': -321, 'is_channel': True, 'title': 'Эфирный',
                'user': {'user_id': 4242},
            })
            found = await asyncio.wait_for(waiter_task, timeout=1)
        self.assertEqual(found['chat_id'], -321)
        self.assertEqual(found['title'], 'Эфирный')
        self.assertTrue(found['is_channel'])
        self.assertEqual(mirror._channel_waiters, [])

        with patch.object(mirror, '_poll_running', True):
            self.assertIsNone(await mirror.find_max_channel(timeout=0.05))
        self.assertEqual(mirror._channel_waiters, [])

    async def test_find_max_channel_standalone_uses_marker_and_types(self):
        client_mock = MagicMock()
        seen = []

        async def fake_updates(marker=None, timeout=30, types=None):
            seen.append((marker, timeout, types))
            if len(seen) == 1:
                return ([{'update_type': 'message_created'}], 500)
            return ([{
                'update_type': 'bot_added', 'chat_id': -999, 'is_channel': True,
                'user': {'user_id': 4242},
            }], 501)

        client_mock.updates = AsyncMock(side_effect=fake_updates)
        with patch.object(mirror.max_post, 'MaxClient', return_value=client_mock), \
                patch.object(mirror, '_poll_running', False), \
                patch.object(mirror.config, 'ADMINS', {4242}):
            found = await mirror.find_max_channel(timeout=5)
        self.assertEqual(found['chat_id'], -999)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][2], 'bot_added')
        self.assertEqual(seen[1][0], 500)
        self.assertLessEqual(seen[0][1], 5)

    async def test_start_webhook_flags_and_runner_cleanup(self):
        def close_coro(coro):
            coro.close()
            return MagicMock()

        with patch.object(mirror, 'MAX_BOT_TOKEN', 'tok'), \
                patch.object(mirror, 'MAX_WEBHOOK_HOST', '127.0.0.1'), \
                patch.object(mirror, 'MAX_WEBHOOK_PORT', 0), \
                patch.object(mirror, 'MAX_WEBHOOK_SECRET', 'sec'), \
                patch.object(mirror, 'MAX_WEBHOOK_URL', 'https://bot.example/max/webhook'), \
                patch.object(mirror, '_spawn', side_effect=close_coro):
            runner, worker = await mirror.start_webhook(object())
            try:
                self.assertIsNone(worker)
                self.assertTrue(mirror.webhook_running())
            finally:
                await runner.cleanup()
        self.assertFalse(mirror.webhook_running())
