# `bot.py` — точка входа

Запускает бота как один asyncio-процесс: инициализирует SQLite, регистрирует роутеры,
поднимает приём обновлений MAX и запускает Telegram long polling.

## Что внутри

- `main()` — собирает приложение: `setup_routers(dp)`, `db.init()`, проверка `BOT_TOKEN`
  и `ADMINS`, получение `BOT_USERNAME` (5 попыток с паузой 3 с), запуск фоновых задач
  и `dp.start_polling(...)`. В `finally` отменяет фоновые задачи и воркер вебхука,
  вызывает `mirror.shutdown()` и очищает `webhook_runner`.
- `background_loop()` — периодический цикл с шагом `REMIND_CHECK_MINUTES` (первый
  проход сразу при старте): доставка отложенных вопросов `flush_deferred_questions()`,
  напоминания `run_reminders()`, эскалация молчания `escalate_silent_assignments()`
  и `auto.tick()`. Каждый блок изолирован своим `try/except` и не роняет цикл.
- `heartbeat_loop()` — раз в минуту вызывает `bot.get_me()` и пишет timestamp
  в `HEARTBEAT_FILE` для watchdog и проверки здоровья при деплое.

## Связи

- Импортирует: `app`, `config`, `db`, `auto`, `mirror`, `assignments`, `handlers`.
- Никто не импортирует `bot.py`: доменные модули не должны зависеть от точки входа.
- Приём MAX-обновлений: при валидном вебхуке (`mirror.webhook_mode()`) поднимается
  `mirror.start_webhook(bot)`, иначе — `mirror.poll_max(bot)` в `bg_tasks`.

## Проверки

- [tests/test_bot_runtime.py](../../tests/test_bot_runtime.py) — жизненный цикл `main()` и фоновые задачи.

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
