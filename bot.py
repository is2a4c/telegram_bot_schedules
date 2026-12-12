"""Точка входа бота: инициализация БД, роутеры, фоновые задачи и polling."""
import asyncio
import logging
import time

import app
import auto
import db
import mirror
from app import HEARTBEAT, bot, dp
from assignments import escalate_silent_assignments, flush_deferred_questions, run_reminders
from checklists import checklist_loop
from config import (
    ADMINS, BOT_TOKEN, POLLING_TIMEOUT, REMIND_AFTER_HOURS, REMIND_CHECK_MINUTES, REMIND_MAX,
)
from handlers import setup_routers

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("media_bot")


async def heartbeat_loop():
    """Раз в минуту проверяет связь с Telegram и обновляет heartbeat для watchdog."""
    while True:
        try:
            me = await bot.get_me()
            if not app.BOT_USERNAME:
                app.BOT_USERNAME = me.username
            HEARTBEAT.write_text(str(int(time.time())))
        except Exception as e:
            log.warning("сердцебиение не прошло: %s", e)
        await asyncio.sleep(60)


async def background_loop():
    """Напоминания (по всем командам разом), эскалация молчания и автопилот."""
    while True:
        await asyncio.sleep(REMIND_CHECK_MINUTES * 60)
        try:
            await flush_deferred_questions()
            sent = await run_reminders()
            if sent:
                log.info("отправлено напоминаний: %s", sent)
        except Exception as e:
            log.exception("сбой в напоминаниях: %s", e)
        try:
            escalated = await escalate_silent_assignments()
            if escalated:
                log.info("эскалировано молчащих назначений: %s", escalated)
        except Exception as e:
            log.exception("сбой в эскалации назначений: %s", e)
        try:
            await auto.tick()
        except Exception as e:
            log.exception("сбой в автопилоте: %s", e)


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
    asyncio.create_task(background_loop())
    asyncio.create_task(checklist_loop())
    asyncio.create_task(heartbeat_loop())
    webhook_runner = webhook_worker = None
    if mirror.webhook_url() and mirror.webhook_problem():
        log.error(
            "MAX_WEBHOOK_URL невалиден: %s; используется long polling",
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
        asyncio.create_task(mirror.poll_max(bot))
    try:
        await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT)
    finally:
        if webhook_worker:
            webhook_worker.cancel()
            try:
                await webhook_worker
            except asyncio.CancelledError:
                pass
        if webhook_runner:
            await webhook_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
