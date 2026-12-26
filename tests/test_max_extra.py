import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import max_post


def _send_ok(mid='m-1'):
    return {'success': True, 'message': {'body': {'mid': mid}}}


class ClientContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.handlers = {}
        self.app = web.Application()
        self.app.router.add_route('*', '/{tail:.*}', self._dispatch)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.api = str(self.client.make_url('')).rstrip('/')
        max_post._send_last.clear()
        max_post._send_locks.clear()
        self.rate_patch = patch.object(max_post, 'RATE_LIMIT_INTERVAL', 0)
        self.rate_patch.start()

    async def asyncTearDown(self):
        self.rate_patch.stop()
        await self.client.close()
        max_post._send_last.clear()
        max_post._send_locks.clear()

    async def _dispatch(self, request):
        body = None
        if request.can_read_body:
            raw = await request.read()
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = raw
        self.requests.append((request.method, request.path, dict(request.query), body))
        handler = self.handlers.get((request.method, request.path))
        if handler is None:
            handler = self.handlers.get(request.path)
        if callable(handler):
            return await handler(request)
        item = handler.pop(0) if isinstance(handler, list) else handler
        if callable(item):
            return await item(request)
        if isinstance(item, tuple):
            status, payload = item
            if isinstance(payload, bytes):
                return web.Response(body=payload, status=status)
            return web.json_response(payload, status=status)
        if isinstance(item, (dict, list)):
            return web.json_response(item)
        return web.json_response({'success': True})

    def _client(self):
        return max_post.MaxClient('tok', self.api)

    async def test_edit_message_contract_variants(self):
        self.handlers[('PUT', '/messages')] = {'success': True}
        mc = self._client()
        buttons = [[{'type': 'callback', 'text': 'Я приду', 'payload': 'pub:join:5'}]]

        result = await mc.edit_message('mid-9', 'x' * 5000, buttons=buttons)
        self.assertTrue(result['success'])
        method, path, query, body = self.requests[-1]
        self.assertEqual((method, path), ('PUT', '/messages'))
        self.assertEqual(query, {'message_id': 'mid-9'})
        self.assertEqual(body['text'], 'x' * 4000)
        self.assertFalse(body['notify'])
        self.assertEqual(body['attachments'], [
            {'type': 'inline_keyboard', 'payload': {'buttons': buttons}}
        ])

        await mc.edit_message('mid-9', 'hi', buttons=[])
        self.assertEqual(self.requests[-1][3]['attachments'], [])

        await mc.edit_message('mid-9', 'hi')
        self.assertNotIn('attachments', self.requests[-1][3])

        self.handlers[('PUT', '/messages')] = {'success': False}
        with self.assertRaises(max_post.MaxError):
            await mc.edit_message('mid-9', 'hi')
        self.handlers[('PUT', '/messages')] = (400, {'message': 'bad'})
        with self.assertRaises(max_post.MaxError):
            await mc.edit_message('mid-9', 'hi')

    async def test_answer_callback_contract(self):
        self.handlers[('POST', '/answers')] = {'success': True}
        mc = self._client()
        await mc.answer_callback('cb-1', 'n' * 300)
        method, path, query, body = self.requests[-1]
        self.assertEqual((method, path), ('POST', '/answers'))
        self.assertEqual(query, {'callback_id': 'cb-1'})
        self.assertEqual(body, {'notification': 'n' * 200})

        self.handlers[('POST', '/answers')] = {}
        with self.assertRaises(max_post.MaxError):
            await mc.answer_callback('cb-1', 'ok')

    async def test_delete_message_contract(self):
        self.handlers[('DELETE', '/messages')] = {'success': True}
        mc = self._client()
        await mc.delete_message('mid-77')
        method, path, query, _ = self.requests[-1]
        self.assertEqual((method, path), ('DELETE', '/messages'))
        self.assertEqual(query, {'message_id': 'mid-77'})

        self.handlers[('DELETE', '/messages')] = {'success': False}
        with self.assertRaises(max_post.MaxError):
            await mc.delete_message('mid-77')

    async def test_send_requires_real_mid(self):
        self.handlers[('POST', '/messages')] = [
            (200, {}),
            (200, b'<html>proxy</html>'),
            (200, {'message': {'body': {}}}),
            (200, _send_ok('real-mid')),
        ]
        mc = self._client()
        for _ in range(3):
            with self.assertRaises(max_post.MaxError):
                await mc.send('chat-1', {'text': 'hi'})
        result = await mc.send('chat-1', {'text': 'hi'})
        self.assertEqual(max_post.message_id(result), 'real-mid')

    async def test_rate_limit_per_chat_id(self):
        timestamps = []
        chat_ids = []

        async def on_post(request):
            timestamps.append(time.monotonic())
            chat_ids.append(request.query.get('chat_id'))
            return web.json_response(_send_ok(f'm{len(timestamps)}'))

        self.handlers[('POST', '/messages')] = on_post
        mc = self._client()
        with patch.object(max_post, 'RATE_LIMIT_INTERVAL', 0.4):
            started = time.monotonic()
            await mc.send('same-chat', {'text': '1'})
            await mc.send('same-chat', {'text': '2'})
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 0.34, 'два сообщения в один чат ушли без обязательной паузы лимитера')
            self.assertGreaterEqual(timestamps[1] - timestamps[0], 0.25)

        timestamps.clear()
        chat_ids.clear()
        max_post._send_last.clear()
        with patch.object(max_post, 'RATE_LIMIT_INTERVAL', 0.4):
            await mc.send('chat-a', {'text': '1'})
            await mc.send('chat-b', {'text': '2'})
        self.assertEqual(chat_ids, ['chat-a', 'chat-b'])
        self.assertLess(timestamps[1] - timestamps[0], 0.3)

    async def test_send_429_and_5xx_retries(self):
        self.handlers[('POST', '/messages')] = [
            (429, {'code': 'too.many.requests'}),
            (503, {'message': 'unavailable'}),
            (200, _send_ok('after-retry')),
        ]
        mc = self._client()
        with patch.object(max_post.asyncio, 'sleep', new=AsyncMock()) as sleep_mock:
            result = await mc.send('chat-retry', {'text': 'hi'})
        self.assertEqual(max_post.message_id(result), 'after-retry')
        posts = [r for r in self.requests if r[0] == 'POST' and r[1] == '/messages']
        self.assertEqual(len(posts), 3)
        self.assertTrue(sleep_mock.await_count >= 2)

    async def test_send_429_respects_retry_after_and_caps_attempts(self):
        calls = []

        async def on_post(request):
            calls.append(1)
            return web.json_response({'message': 'limit'}, status=429)

        self.handlers[('POST', '/messages')] = on_post
        mc = self._client()
        with patch.object(max_post.asyncio, 'sleep', new=AsyncMock()) as sleep_mock:
            with self.assertRaises(max_post.MaxError) as ctx:
                await mc.send('chat-429', {'text': 'hi'})
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(c.args[0] >= 1.0 for c in sleep_mock.await_args_list))

    async def test_attachment_not_ready_uses_long_delays(self):
        self.handlers[('POST', '/messages')] = [
            (200, {'code': 'attachment.not.ready'}),
            (200, {'code': 'attachment.not.ready'}),
            (200, _send_ok('ready')),
        ]
        mc = self._client()
        with patch.object(max_post.asyncio, 'sleep', new=AsyncMock()) as sleep_mock:
            result = await mc.send('chat-vid', {'text': 'video'})
        self.assertEqual(max_post.message_id(result), 'ready')
        delays = [
            c.args[0] for c in sleep_mock.await_args_list
            if isinstance(c.args[0], (int, float)) and c.args[0] >= 5
        ]
        self.assertEqual(delays[:2], [5, 10])

    async def test_publish_does_not_drop_image_on_not_ready_timeout(self):
        self.handlers[('POST', '/messages')] = (200, {'code': 'attachment.not.ready'})
        upload_calls = 0

        async def upload_handler(request):
            nonlocal upload_calls
            upload_calls += 1
            if upload_calls == 1:
                return web.json_response({'url': f'{self.api}/upload-file'})
            return web.json_response({'token': 'img-token'})

        self.handlers[('POST', '/uploads')] = upload_handler
        self.handlers[('POST', '/upload-file')] = upload_handler
        with patch.object(max_post, 'ATTACHMENT_NOT_READY_DELAYS', (0.01, 0.01)):
            with self.assertRaises(max_post.MaxError) as ctx:
                await max_post.publish('tok', self.api, 'chan', 'текст',
                                       {'youtube': 'https://youtu.be/1'}, b'img')
        self.assertIn('Изображение', str(ctx.exception))
        sent = [r for r in self.requests if r[0] == 'POST' and r[1] == '/messages']
        self.assertTrue(sent)
        self.assertTrue(all('attachments' in r[3] for r in sent))

    async def test_subscribe_requires_success_true(self):
        self.handlers[('POST', '/subscriptions')] = [
            (200, {'url': 'no-success'}), (200, {}), (200, {'success': False}),
        ]
        mc = self._client()
        for _ in range(3):
            with self.assertRaises(max_post.MaxError):
                await mc.subscribe('https://bot.example/hook', secret='s')
        self.handlers[('POST', '/subscriptions')] = (200, {'success': True})
        result = await mc.subscribe('https://bot.example/hook', secret='s')
        self.assertTrue(result['success'])

    async def test_updates_accepts_list_and_string_types(self):
        self.handlers[('GET', '/updates')] = {'updates': [], 'marker': 12}
        mc = self._client()
        _, marker = await mc.updates(10, timeout=5, types=['message_created', 'bot_added'])
        self.assertEqual(marker, 12)
        self.assertEqual(self.requests[-1][2]['types'], 'message_created,bot_added')
        self.assertEqual(self.requests[-1][2]['marker'], '10')

        await mc.updates(None, timeout=5, types='bot_added')
        self.assertEqual(self.requests[-1][2]['types'], 'bot_added')
        self.assertNotIn('marker', self.requests[-1][2])

    async def test_network_errors_wrapped_in_max_error(self):
        mc = max_post.MaxClient('tok', 'http://127.0.0.1:1')
        with self.assertRaises(max_post.MaxError):
            await mc.updates(timeout=1)
        with self.assertRaises(max_post.MaxError):
            await mc.send('chat', {'text': 'x'})
        with self.assertRaises(max_post.MaxError):
            await mc.edit_message('m1', 'x')

    async def test_find_channel_standalone_uses_types_and_marker(self):
        self.handlers[('GET', '/updates')] = [
            {'updates': [{'update_type': 'message_created'}], 'marker': 44},
            {'updates': [{'update_type': 'bot_added', 'chat_id': -555, 'is_channel': True}], 'marker': 45},
        ]
        chat_id = await max_post.find_channel('tok', self.api, timeout=10)
        self.assertEqual(chat_id, -555)
        gets = [r for r in self.requests if r[0] == 'GET']
        self.assertEqual(gets[0][2].get('types'), 'bot_added')
        self.assertEqual(gets[1][2].get('marker'), '44')


if __name__ == '__main__':
    unittest.main()
