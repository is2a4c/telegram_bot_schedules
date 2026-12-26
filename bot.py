"""Точка входа бота: инициализация БД, роутеры, фоновые задачи и polling."""
import asyncio
import contextlib
import logging
import time

import app
import auto
import db
import mirror
from app import HEARTBEAT, bot, dp
from assignments import escalate_silent_assignments, flush_deferred_questions, run_reminders
from config import (
    ADMINS, BOT_TOKEN, POLLING_TIMEOUT, REMIND_AFTER_HOURS, REMIND_CHECK_MINUTES, REMIND_MAX,
)
from handlers import setup_routers

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("media_bot")


async def heartbeat_loop():
    """Раз в минуту проверяет связь с Telegram и обновляет heartbeat для watchdog/деплоя."""
    while True:
        try:
            me = await bot.get_me()
            if not app.BOT_USERNAME:
                app.BOT_USERNAME = me.username
            HEARTBEAT.write_text(str(int(time.time())))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("сердцебиение не прошло: %s", e)
        await asyncio.sleep(60)


async def background_loop():
    """Напоминания, эскалация молчания и автопилот/синхронизация ближайшего служения."""
    while True:
        try:
            await flush_deferred_questions()
            sent = await run_reminders()
            if sent:
                log.info("отправлено напоминаний: %s", sent)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("сбой в напоминаниях")
        try:
            escalated = await escalate_silent_assignments()
            if escalated:
                log.info("эскалировано молчащих назначений: %s", escalated)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("сбой в эскалации назначений")
        try:
            await auto.tick()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("сбой в автопилоте")
        await asyncio.sleep(max(0, REMIND_CHECK_MINUTES * 60))


async def main():
    if not dp.sub_routers:
        setup_routers(dp)
    db.init()
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    if not ADMINS:
        log.warning(
            "ADMINS пуст — суперадминов нет: создавать команды и назначать кураторов "
            "некому. Впиши свой tg id в ADMINS в .env и перезапусти бота."
        )
    for attempt in range(5):
        try:
            me = await bot.get_me()
            app.BOT_USERNAME = me.username
            break
        except Exception as e:
            log.warning("get_me не прошёл при старте (попытка %s/5): %s", attempt + 1, e)
            await asyncio.sleep(3)
    else:
        log.warning("не получил username бота при старте — диплинк-кнопки временно недоступны")
    log.info(
        "бот запущен; напоминание через %g ч. (до %s раз), фоновая проверка каждые %g мин.",
        REMIND_AFTER_HOURS, REMIND_MAX, REMIND_CHECK_MINUTES,
    )
    bg_tasks = [
        asyncio.create_task(background_loop(), name="media-bot-background"),
        asyncio.create_task(heartbeat_loop(), name="media-bot-heartbeat"),
    ]
    webhook_runner = webhook_worker = None
    if mirror.webhook_url() and mirror.webhook_problem():
        log.error(
            "MAX_WEBHOOK_URL невалиден или нет секрета: %s; используется long polling",
            mirror.webhook_problem(),
        )
    if mirror.webhook_mode():
        log.info("MAX: режим вебхука, %s", mirror.webhook_url())
        try:
            webhook_runner, webhook_worker = await mirror.start_webhook(bot)
        except Exception:
            log.exception("MAX: приёмник вебхука не поднялся; перехожу на long polling")
            webhook_runner = webhook_worker = None
    if webhook_runner is None:
        bg_tasks.append(asyncio.create_task(mirror.poll_max(bot), name="media-bot-max-poll"))
    try:
        await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT)
    finally:
        for task in bg_tasks:
            if task and not task.done():
                task.cancel()
        if webhook_worker:
            webhook_worker.cancel()
        with contextlib.suppress(Exception):
            await mirror.shutdown()
        for task in bg_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if webhook_worker:
            with contextlib.suppress(asyncio.CancelledError):
                await webhook_worker
        if webhook_runner:
            await webhook_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
