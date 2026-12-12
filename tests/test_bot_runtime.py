import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import bot


class BotRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_writes_unix_timestamp_and_sets_username(self):
        with tempfile.TemporaryDirectory() as tmp:
            heartbeat = Path(tmp) / 'heartbeat'
            with (
                patch.object(bot, 'HEARTBEAT', heartbeat),
                patch.object(app, 'BOT_USERNAME', ''),
                patch.object(app.bot, 'get_me', new=AsyncMock(
                    return_value=SimpleNamespace(username='media_test_bot')
                )),
            ):
                task = asyncio.create_task(bot.heartbeat_loop())
                try:
                    for _ in range(50):
                        if heartbeat.exists():
                            break
                        await asyncio.sleep(0.01)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

            before = int(time.time())
            self.assertEqual(int(heartbeat.read_text()), before)
            self.assertEqual(app.BOT_USERNAME, 'media_test_bot')

    async def test_heartbeat_survives_unwritable_path(self):
        with patch.object(bot, 'HEARTBEAT', Path('/nonexistent_dir/heartbeat')):
            with (
                patch.object(app.bot, 'get_me', new=AsyncMock(
                    return_value=SimpleNamespace(username='media_test_bot')
                )),
                self.assertLogs('media_bot', level='WARNING') as logs,
            ):
                task = asyncio.create_task(bot.heartbeat_loop())
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        self.assertTrue(any('сердцебиение не прошло' in line for line in logs.output))

    async def test_background_loop_isolates_step_failures(self):
        with (
            patch.object(bot, 'REMIND_CHECK_MINUTES', 0),
            patch.object(bot, 'flush_deferred_questions', new=AsyncMock()) as flush,
            patch.object(bot, 'run_reminders', new=AsyncMock(
                side_effect=[RuntimeError('remind down'), asyncio.CancelledError()]
            )) as remind,
            patch.object(bot, 'escalate_silent_assignments', new=AsyncMock(return_value=1)) as esc,
            patch.object(bot.auto, 'tick', new=AsyncMock(
                side_effect=RuntimeError('auto down')
            )) as tick,
        ):
            with self.assertLogs('media_bot', level='ERROR') as logs:
                with self.assertRaises(asyncio.CancelledError):
                    await bot.background_loop()

        self.assertEqual(flush.await_count, 2)
        self.assertEqual(remind.await_count, 2)
        esc.assert_awaited_once()
        tick.assert_awaited_once()
        self.assertTrue(any('сбой в напоминаниях' in line for line in logs.output))
        self.assertTrue(any('сбой в автопилоте' in line for line in logs.output))

    async def test_main_exits_without_bot_token(self):
        with patch.object(bot, 'BOT_TOKEN', ''):
            with self.assertRaises(SystemExit):
                await bot.main()

    async def test_main_starts_polling_and_cleans_up_webhook_worker(self):
        worker = asyncio.create_task(asyncio.sleep(3600))
        runner = SimpleNamespace(cleanup=AsyncMock())
        with (
            patch.object(bot.db, 'init'),
            patch.object(bot, 'ADMINS', (900,)),
            patch.object(app.bot, 'get_me', new=AsyncMock(side_effect=RuntimeError('offline'))),
            patch.object(bot, 'background_loop', return_value=None),
            patch.object(bot, 'checklist_loop', return_value=None),
            patch.object(bot, 'heartbeat_loop', return_value=None),
            patch.object(bot.mirror, 'webhook_url', return_value='https://example.test/hook'),
            patch.object(bot.mirror, 'webhook_problem', return_value='bad host'),
            patch.object(bot.mirror, 'webhook_mode', return_value=True),
            patch.object(bot.mirror, 'start_webhook', new=AsyncMock(return_value=(runner, worker))),
            patch.object(app.dp, 'start_polling', new=AsyncMock()),
            self.assertLogs('media_bot', level='WARNING') as logs,
        ):
            await bot.main()

        self.assertTrue(any('не получил username бота' in line for line in logs.output))
        runner.cleanup.assert_awaited_once()
        self.assertTrue(worker.cancelled() or worker.done())

    async def test_main_starts_max_polling_when_webhook_unavailable(self):
        with (
            patch.object(bot.db, 'init'),
            patch.object(app.bot, 'get_me', new=AsyncMock(
                return_value=SimpleNamespace(username='media_test_bot')
            )),
            patch.object(bot, 'background_loop', return_value=None),
            patch.object(bot, 'checklist_loop', return_value=None),
            patch.object(bot, 'heartbeat_loop', return_value=None),
            patch.object(bot.mirror, 'webhook_url', return_value=''),
            patch.object(bot.mirror, 'webhook_mode', return_value=False),
            patch.object(bot.mirror, 'poll_max', return_value=None) as poll_max,
            patch.object(app.dp, 'start_polling', new=AsyncMock()),
        ):
            await bot.main()

        poll_max.assert_called_once_with(app.bot)


if __name__ == '__main__':
    unittest.main()
