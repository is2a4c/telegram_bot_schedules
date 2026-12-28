# `app.py` — общие объекты aiogram

Создаёт единственные экземпляры `Bot` и `Dispatcher` и общие Telegram-объекты.
Бизнес-логики здесь нет, поэтому `app` можно безопасно импортировать откуда угодно.

## Что внутри

- `bot` — `Bot` с `AiohttpSession` (при заданном `PROXY_URL` сессия идёт через прокси).
- `dp` — единый `Dispatcher`; роутеры подключаются в `bot.main()` через `setup_routers(dp)`.
- `PERSON_KEYBOARD` — постоянная reply-клавиатура с кнопкой «❌ Не смогу» (`CANT_SERVE`).
- `CANT_SERVE` — текст кнопки отказа от участия.
- `BOT_USERNAME` — username бота в Telegram; заполняется при старте и в `heartbeat_loop`,
  используется для диплинк-кнопок привязки групп.
- `HEARTBEAT` — `Path` к heartbeat-файлу из `HEARTBEAT_FILE`.

## Связи

- Импортирует только `config`.
- Используется в `handlers/*`, `assignments.py`, `notifier.py`, `access.py` и `bot.py` —
  обращения к API всегда идут через этот единый `bot`, чтобы не плодить сессии.

## Проверки

- [tests/test_bot_runtime.py](../../tests/test_bot_runtime.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
