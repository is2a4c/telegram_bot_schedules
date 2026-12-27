import asyncio
import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import assignments
import config
import db
import max_post
import mirror


def _callback_update(
    callback_id: str = 'cb-sec-1',
    payload: str = 'pub:join:42',
    user: Optional[dict] = None,
) -> dict:
    if user is None:
        user = {'user_id': 9001, 'username': 'forged_nick', 'first_name': 'Петр', 'last_name': 'Сидоров'}
    return {
        'update_type': 'message_callback',
        'callback': {'callback_id': callback_id, 'payload': payload, 'user': user},
        'message': {'body': {'mid': 'mid-sec-1'}, 'recipient': {'chat_id': -777}},
    }


class MirrorDbBase(unittest.IsolatedAsyncioTestCase):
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
        mirror._max_bot_id = None
        mirror._max_bot_id_attempt = 0.0

    def tearDown(self):
        for task in list(mirror._bg_tasks):
            task.cancel()
        mirror._bg_tasks.clear()
        mirror._channel_waiters.clear()
        mirror._max_bot_id = None
        mirror._max_bot_id_attempt = 0.0
        self.token_patch.stop()
        self.path_patch.stop()
        self.tmp.cleanup()


class MaxCallbackSecurityTests(MirrorDbBase):
    def _client_mock(self) -> MagicMock:
        client = MagicMock()
        client.answer_callback = AsyncMock(return_value={'success': True})
        return client

    async def test_passes_real_max_user_id_and_records_dedup_before_fanout(self):
        order = []
        client = self._client_mock()
        plan = {'schedule_id': 42}

        async def fake_prepare(*args, **kwargs):
            order.append('db')
            return 'Ты записан!', plan

        async def fake_answer(cb_id, text):
            self.assertTrue(db.mirror_known('max_cb', cb_id))
            order.append('answer')
            return {'success': True}

        async def fake_fanout(p):
            self.assertIs(p, plan)
            self.assertTrue(db.mirror_known('max_cb', 'cb-sec-1'))
            order.append('fanout')

        client.answer_callback = AsyncMock(side_effect=fake_answer)
        prepare = AsyncMock(side_effect=fake_prepare)
        fanout = AsyncMock(side_effect=fake_fanout)
        with patch.object(assignments, 'prepare_schedule_callback', prepare, create=True), \
                patch.object(assignments, 'run_volunteer_plan', fanout, create=True):
            await mirror.handle_max_update(object(), _callback_update(), client=client)
            await mirror.handle_max_update(object(), _callback_update(), client=client)

        self.assertEqual(order, ['db', 'answer', 'fanout'])
        self.assertEqual(prepare.await_count, 1)
        self.assertEqual(fanout.await_count, 1)
        args, kwargs = prepare.await_args
        self.assertEqual(args, ('join', 42))
        self.assertEqual(kwargs['platform'], 'max')
        self.assertEqual(kwargs['max_user_id'], '9001')
        self.assertEqual(kwargs['username'], 'forged_nick')
        self.assertEqual(kwargs['chat_id'], '-777')
        self.assertEqual(kwargs['message_id'], 'mid-sec-1')
        client.answer_callback.assert_awaited_once_with('cb-sec-1', 'Ты записан!')

    async def test_fanout_error_does_not_lose_dedup_or_block_redelivery(self):
        client = self._client_mock()
        prepare = AsyncMock(return_value=('Записан', {'schedule_id': 42}))
        fanout = AsyncMock(side_effect=RuntimeError('tg network down'))
        with patch.object(assignments, 'prepare_schedule_callback', prepare, create=True), \
                patch.object(assignments, 'run_volunteer_plan', fanout, create=True):
            await mirror.handle_max_update(object(), _callback_update(), client=client)
            self.assertTrue(db.mirror_known('max_cb', 'cb-sec-1'))
            await mirror.handle_max_update(object(), _callback_update(), client=client)
        self.assertEqual(prepare.await_count, 1)
        self.assertEqual(fanout.await_count, 1)
        client.answer_callback.assert_awaited_once_with('cb-sec-1', 'Записан')

    async def test_webhook_callback_survives_fanout_error_and_timeout_boundary(self):
        app = mirror.make_webhook_app(object(), secret='super_secret_123')
        update = _callback_update(callback_id='cb-web-1')
        prepare = AsyncMock(return_value=('Готово', {'schedule_id': 42}))
        fanout = AsyncMock(side_effect=RuntimeError('dm failed'))
        async with TestClient(TestServer(app)) as http:
            with patch.object(assignments, 'prepare_schedule_callback', prepare, create=True), \
                    patch.object(assignments, 'run_volunteer_plan', fanout, create=True):
                r1 = await http.post(
                    '/max/webhook', json=update, headers={'X-Max-Bot-Api-Secret': 'super_secret_123'})
                r2 = await http.post(
                    '/max/webhook', json=update, headers={'X-Max-Bot-Api-Secret': 'super_secret_123'})
        self.assertEqual(r1.status, 200)
        self.assertEqual(r2.status, 200)
        self.assertTrue(db.mirror_known('max_cb', 'cb-web-1'))
        self.assertEqual(prepare.await_count, 1)

    async def test_missing_user_id_passes_none_and_bad_schedule_id_deduped(self):
        client = self._client_mock()
        prepare = AsyncMock(return_value=('ok', None))
        fanout = AsyncMock()
        with patch.object(assignments, 'prepare_schedule_callback', prepare, create=True), \
                patch.object(assignments, 'run_volunteer_plan', fanout, create=True):
            await mirror.handle_max_update(
                object(), _callback_update(callback_id='cb-nouser', user={}), client=client)
            self.assertIsNone(prepare.await_args.kwargs['max_user_id'])

            bad = _callback_update(callback_id='cb-bad', payload='pub:clean:notanint')
            await mirror.handle_max_update(object(), bad, client=client)
            self.assertTrue(db.mirror_known('max_cb', 'cb-bad'))
            await mirror.handle_max_update(object(), bad, client=client)
        self.assertEqual(prepare.await_count, 1)
        client.answer_callback.assert_awaited_with('cb-bad', 'Некорректная кнопка')

    async def test_integration_real_prepare_binds_by_max_user_id_not_username(self):
        from datetime import timedelta

        from notifications import local_now

        team = db.create_team('Команда MAX')
        role = db.add_role(team, '🎧', 'Звук', 3, key='sound')
        victim_id = db.add_person(team, 'Иван', 'same_nick', [(role, 'responsible')])
        max_person = db.upsert_passive_max_person('555001', 'Иван', team_id=team)
        iso = (local_now().date() + timedelta(days=5)).isoformat()
        sid = db.create_schedule(team, iso)
        with db.conn() as c:
            c.execute("UPDATE schedules SET status = 'published' WHERE id = ?", (sid,))

        client = self._client_mock()
        first = _callback_update(callback_id='cb-int-1', payload=f'pub:join:{sid}', user={
            'user_id': 555001, 'username': 'same_nick', 'first_name': 'Иван',
        })
        second = _callback_update(callback_id='cb-int-2', payload=f'pub:join:{sid}', user={
            'user_id': 666002, 'username': 'same_nick', 'first_name': 'Иван',
        })
        with patch.object(assignments, '_run_volunteer_plan', new=AsyncMock(return_value=None)):
            await mirror.handle_max_update(object(), first, client=client)
            await mirror.handle_max_update(object(), second, client=client)

        rows = [a for a in db.assignments_of(sid) if a['status'] in ('pending', 'confirmed')]
        person_ids = {r['person_id'] for r in rows}
        self.assertIn(max_person['id'], person_ids)
        self.assertNotIn(victim_id, person_ids)
        self.assertEqual(len(rows), 2)
        self.assertTrue(db.mirror_known('max_cb', 'cb-int-1'))
        self.assertTrue(db.mirror_known('max_cb', 'cb-int-2'))


class BotAddedSecurityTests(MirrorDbBase):
    async def test_untrusted_bot_added_does_not_resolve_waiter(self):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        mirror._channel_waiters.append(fut)
        with patch.object(config, 'ADMINS', {555}):
            untrusted = [
                {'update_type': 'bot_added', 'chat_id': -1, 'is_channel': True,
                 'user': {'user_id': 666}},
                {'update_type': 'bot_added', 'chat_id': -2, 'is_channel': False,
                 'user': {'user_id': 555}},
                {'update_type': 'bot_added', 'chat_id': -3,
                 'user': {'user_id': 555}},
                {'update_type': 'bot_added', 'chat_id': -4, 'is_channel': True},
                {'update_type': 'bot_added', 'chat_id': -5, 'is_channel': True,
                 'user': {'user_id': True}},
                {'update_type': 'bot_added', 'chat_id': -6, 'is_channel': True,
                 'user': {'user_id': 'abc'}},
            ]
            for update in untrusted:
                await mirror.handle_max_update(object(), update)
                self.assertFalse(fut.done())
                self.assertIn(fut, mirror._channel_waiters)

            await mirror.handle_max_update(object(), {
                'update_type': 'bot_added', 'chat_id': -7, 'is_channel': True,
                'title': 'Канал админа', 'user': {'user_id': '555'},
            })
        self.assertTrue(fut.done())
        self.assertEqual(fut.result(), {'chat_id': -7, 'title': 'Канал админа', 'is_channel': True})
        mirror._channel_waiters.remove(fut)

    async def test_find_max_channel_under_poll_waits_for_trusted_event(self):
        with patch.object(config, 'ADMINS', {42}), patch.object(mirror, '_poll_running', True):
            task = asyncio.create_task(mirror.find_max_channel(timeout=1))
            await asyncio.sleep(0.02)
            self.assertEqual(len(mirror._channel_waiters), 1)
            await mirror.handle_max_update(object(), {
                'update_type': 'bot_added', 'chat_id': -111, 'is_channel': True,
                'user': {'user_id': 999},
            })
            await mirror.handle_max_update(object(), {
                'update_type': 'bot_added', 'chat_id': -222, 'is_channel': False,
                'user': {'user_id': 42},
            })
            self.assertFalse(task.done())
            await mirror.handle_max_update(object(), {
                'update_type': 'bot_added', 'chat_id': -333, 'is_channel': True,
                'user': {'user_id': 42}, 'title': 'Официальный',
            })
            found = await asyncio.wait_for(task, timeout=1)
        self.assertEqual(found['chat_id'], -333)
        self.assertEqual(mirror._channel_waiters, [])

    async def test_standalone_fallback_skips_untrusted_events(self):
        client = MagicMock()
        updates_pages = [
            ([
                {'update_type': 'bot_added', 'chat_id': -1, 'is_channel': True,
                 'user': {'user_id': 999}},
                {'update_type': 'bot_added', 'chat_id': -2, 'is_channel': False,
                 'user': {'user_id': 42}},
            ], 10),
            ([
                {'update_type': 'bot_added', 'chat_id': -3, 'is_channel': True,
                 'user': {'user_id': 42}, 'title': 'Настоящий'},
            ], 11),
        ]

        async def fake_updates(marker=None, timeout=30, types=None):
            return updates_pages.pop(0)

        client.updates = AsyncMock(side_effect=fake_updates)
        with patch.object(config, 'ADMINS', {42}), \
                patch.object(mirror, '_poll_running', False), \
                patch.object(mirror.max_post, 'MaxClient', return_value=client):
            found = await mirror.find_max_channel(timeout=5)
        self.assertEqual(found['chat_id'], -3)
        self.assertEqual(found['title'], 'Настоящий')


class MaxBotIdTests(MirrorDbBase):
    async def test_own_messages_ignored_and_lazy_init_rate_limited(self):
        client = MagicMock()
        client.get_me = AsyncMock(return_value={'user_id': 777001})
        own_msg = {
            'update_type': 'message_created',
            'message': {
                'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                'body': {'mid': 'mid-own-1', 'text': 'свой пост'},
                'sender': {'user_id': 777001},
            },
        }
        with patch.object(mirror, 'max_message_to_tg', new=AsyncMock(return_value=True)) as to_tg:
            await mirror.handle_max_update(object(), own_msg, client=client)
            self.assertEqual(mirror._max_bot_id, '777001')
            self.assertTrue(db.mirror_known('max', 'mid-own-1'))
            to_tg.assert_not_awaited()

            client.get_me.side_effect = RuntimeError('network down')
            client.get_me.reset_mock()
            mirror._max_bot_id = None
            mirror._max_bot_id_attempt = time.monotonic() - 10
            for mid in ('mid-human-1', 'mid-human-2'):
                msg = {
                    'update_type': 'message_created',
                    'message': {
                        'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                        'body': {'mid': mid, 'text': 'пост'},
                        'sender': {'user_id': 555},
                    },
                }
                with patch.object(mirror, 'max_message_to_tg', new=AsyncMock(return_value=True)) as to_tg2:
                    await mirror.handle_max_update(object(), msg, client=client)
                    to_tg2.assert_awaited_once()
            self.assertEqual(client.get_me.await_count, 0)

            mirror._max_bot_id_attempt = time.monotonic() - mirror.MAX_BOT_ID_RETRY_SEC - 1
            for mid in ('mid-human-3', 'mid-human-4'):
                msg = {
                    'update_type': 'message_created',
                    'message': {
                        'recipient': {'chat_type': 'channel', 'chat_id': 'max-chan'},
                        'body': {'mid': mid, 'text': 'пост'},
                        'sender': {'user_id': 555},
                    },
                }
                with patch.object(mirror, 'max_message_to_tg', new=AsyncMock(return_value=True)):
                    await mirror.handle_max_update(object(), msg, client=client)
            self.assertEqual(client.get_me.await_count, 1)


class WebhookSecurityTests(unittest.IsolatedAsyncioTestCase):
    def test_empty_secret_raises_value_error(self):
        with self.assertRaises(ValueError):
            mirror.make_webhook_app(object(), secret='')
        with patch.object(mirror, 'MAX_WEBHOOK_SECRET', ''):
            with self.assertRaises(ValueError):
                mirror.make_webhook_app(object())

    def test_webhook_problem_secret_format(self):
        url = 'https://bot.example.com/max/webhook'
        with patch.object(mirror, 'MAX_WEBHOOK_URL', url):
            for bad in ('abcd', 'a' * 257, 'bad secret', 'секрет12345', 'abc\ndef', 'abc+$'):
                with patch.object(mirror, 'MAX_WEBHOOK_SECRET', bad):
                    problem = mirror.webhook_problem()
                    self.assertIn('MAX_WEBHOOK_SECRET', problem)
                    self.assertFalse(mirror.webhook_mode())
            with patch.object(mirror, 'MAX_WEBHOOK_SECRET', 'abcde'):
                self.assertEqual(mirror.webhook_problem(), '')
            with patch.object(mirror, 'MAX_WEBHOOK_SECRET', 'A_b-1234567890XYZ'):
                self.assertEqual(mirror.webhook_problem(), '')


class ConfigSecretTests(unittest.TestCase):
    def setUp(self):
        self.old_env = {k: os.environ.get(k) for k in ('MAX_WEBHOOK_URL', 'MAX_WEBHOOK_SECRET')}

    def tearDown(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(config)

    def _reload(self, url: str, secret: str):
        os.environ['MAX_WEBHOOK_URL'] = url
        if secret is None:
            os.environ.pop('MAX_WEBHOOK_SECRET', None)
        else:
            os.environ['MAX_WEBHOOK_SECRET'] = secret
        importlib.reload(config)
        return config.MAX_WEBHOOK_URL

    def test_invalid_secret_disables_webhook_url(self):
        url = 'https://bot.example.com/max/webhook'
        with self.assertLogs('config', level='WARNING'):
            self.assertEqual(self._reload(url, 'bad secret!'), '')
        with self.assertLogs('config', level='WARNING'):
            self.assertEqual(self._reload(url, 'abcd'), '')
        with self.assertLogs('config', level='WARNING'):
            self.assertEqual(self._reload(url, 'a' * 257), '')
        with self.assertLogs('config', level='WARNING'):
            self.assertEqual(self._reload(url, None), '')

    def test_valid_protocol_secret_keeps_url_and_warns_if_short(self):
        url = 'https://bot.example.com/max/webhook'
        with self.assertLogs('config', level='WARNING') as logs:
            self.assertEqual(self._reload(url, 'abc12'), url)
        self.assertTrue(any('16' in line for line in logs.output))
        self.assertEqual(self._reload(url, 'A-b_c1234567890ef'), url)


class MaxClientSecurityTests(unittest.IsolatedAsyncioTestCase):
    def _fake_client_session(self, upload_url: str):
        calls = []

        class FakeResponse:
            status = 200

            async def json(self, content_type=None):
                return {'url': upload_url} if not calls or len(calls) == 1 else {'token': 'tok-img'}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class FakeSession:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def post(self, url, **kwargs):
                calls.append((url, kwargs))
                resp = FakeResponse()
                if url.endswith('/uploads'):
                    resp.json = AsyncMock(return_value={'url': upload_url})
                else:
                    resp.json = AsyncMock(return_value={'token': 'tok-img'})
                return resp

        return FakeSession, calls

    async def test_upload_to_evil_host_never_sends_token(self):
        evil_urls = [
            'https://evil.example.com/upload',
            'https://max.ru.evil.com/upload',
            'https://notmax.ru/upload',
            'http://cdn.max.ru/upload',
            'http://omub.okcdn.ru/upload.do',
            'ftp://max.ru/upload',
        ]
        for url in evil_urls:
            session_cls, calls = self._fake_client_session(url)
            mc = max_post.MaxClient('super-token', 'https://platform-api.max.ru')
            with patch.object(max_post.aiohttp, 'ClientSession', session_cls):
                with self.assertRaises(ValueError):
                    await mc.upload_media(b'img')
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0][0].endswith('/uploads'))
            self.assertEqual(calls[0][1].get('headers'), {'Authorization': 'super-token'})

    async def test_allowed_cdn_hosts_send_ssl_param(self):
        allowed = [
            'https://cdn.max.ru/upload',
            'https://platform-api.max.ru/upload',
            'https://omub.okcdn.ru/upload.do',
            'https://i.mycdn.me/upload',
            'http://127.0.0.1:9999/upload-file',
        ]
        for url in allowed:
            session_cls, calls = self._fake_client_session(url)
            mc = max_post.MaxClient('super-token', 'https://platform-api.max.ru')
            with patch.object(max_post.aiohttp, 'ClientSession', session_cls):
                token = await mc.upload_media(b'img')
            self.assertEqual(token, 'tok-img')
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][0], url)
            self.assertIn('ssl', calls[1][1])
            self.assertIs(calls[1][1]['ssl'], True)

    async def test_loopback_http_upload_works_end_to_end(self):
        received = []

        async def uploads_handler(request):
            return web.json_response({'url': f'http://127.0.0.1:{request.url.port}/upload-file'})

        async def upload_file_handler(request):
            received.append(dict(request.headers))
            return web.json_response({'token': 'real-token'})

        app = web.Application()
        app.router.add_post('/uploads', uploads_handler)
        app.router.add_post('/upload-file', upload_file_handler)
        async with TestClient(TestServer(app)) as client:
            api = str(client.make_url('')).rstrip('/')
            mc = max_post.MaxClient('tok', api)
            self.assertEqual(await mc.upload_image(b'bytes'), 'real-token')
        self.assertEqual(len(received), 1)

    async def test_get_me_calls_me_endpoint(self):
        async def me_handler(request):
            self.assertEqual(request.headers.get('Authorization'), 'tok')
            return web.json_response({'user_id': 321, 'name': 'Bot'})

        app = web.Application()
        app.router.add_get('/me', me_handler)
        async with TestClient(TestServer(app)) as client:
            api = str(client.make_url('')).rstrip('/')
            mc = max_post.MaxClient('tok', api)
            self.assertEqual((await mc.get_me())['user_id'], 321)


if __name__ == '__main__':
    unittest.main()
