# `mirror.py` — зеркало каналов и транспорт MAX

Двустороннее зеркало постов между Telegram-каналом (`TG_POST_CHAT_ID` или `/postchannel`)
и MAX-каналом (`MAX_CHANNEL_ID` или `/maxchannel`), а также приём всех обновлений MAX:
через вебхук (`aiohttp.web`) или long polling.

## Каналы и режим

- `max_channel()`, `tg_channel()` — id каналов: сначала из `app_settings` (сохранённые
  командами), затем из env.
- `enabled()` — зеркало работает, если заданы оба канала и `app_settings` не выставлен
  `mirror_enabled = 0` (управление `/mirror on|off`).
- `status_text()`, `webhook_url()`, `webhook_problem()`, `webhook_mode()`, `webhook_running()`.
- `webhook_mode()` возвращает `True` только при валидном HTTPS URL на порту 443 и
  непустом валидном `MAX_WEBHOOK_SECRET` — иначе используется long polling.

## Зеркалирование

- **Telegram → MAX**: `on_tg_post(bot, message)` (вызывается для постов канала) и
  `tg_posts_to_max(bot, messages)`. Альбомы собираются с дебаунсом `ALBUM_DEBOUNCE`
  (1.2 с) в одно сообщение/альбом MAX. HTML Telegram переводится в разметку MAX
  (`tg_html_to_max`), длинный текст режется `split_chunks` (лимит MAX 4000 символов),
  файл больше 20 МБ пропускается с записью в лог. Если MAX не принял вложение, текст
  сохраняется отдельным сообщением.
- **MAX → Telegram**: `handle_max_update` → `max_message_to_tg`. Разметка MAX
  конвертируется в HTML (`max_markup_to_html`), лимит TG 4096 / подписи 1024 учитывается.
  Опрос MAX переносится текстом.
- **Защита от петель и дублей**: свои сообщения записываются в `mirror_map`
  (`mirror_add` / `mirror_known` / `ignore` / `seen`, очистка старше 90 дней), а посты
  расписаний из `published_posts` и копии, отправленные самим зеркалом, пропускаются.
- Дедупликация входящих вебхуков по `mid` и `message_callback` от кнопок расписания:
  сначала `assignments.prepare_schedule_callback` (SQLite) и сразу `answer_callback`,
  затем сетевой `run_volunteer_plan`. Проверка `_trusted_bot_added` не доверяет поддельному
  событию добавления бота.

## Приём обновлений MAX

- `poll_max(bot)` — цикл `GET /updates` с marker в `app_settings`; при старте снимает
  старые вебхук-подписки (иначе MAX не отдаёт события polling). Единственный потребитель
  `/updates` в polling-режиме; событие `bot_added` для `/maxchannel` получается через
  `asyncio.Future`. Ретраи сетевых сбоев — `UPDATE_RETRY_DELAYS`.
- `make_webhook_app(bot=None, secret=None)` и `start_webhook(bot)` — локальный HTTP-сервер
  на `MAX_WEBHOOK_HOST:MAX_WEBHOOK_PORT` (по умолчанию `127.0.0.1:8081`), путь
  `MAX_WEBHOOK_PATH` (`/max/webhook`). Подписка с `WEBHOOK_UPDATE_TYPES`
  (`message_created`, `message_callback`, `bot_added`). Заголовок `X-Max-Bot-Api-Secret`
  сверяется с секретом через `hmac.compare_digest` (несовпадение — `403`, битый JSON — `400`).
  События обрабатываются синхронно внутри HTTP-запроса с таймаутом 25 с на событие:
  `200` только после успешной обработки, при ошибке — `500`, чтобы MAX повторил доставку.
  Публичный адрес — reverse proxy (Caddy/nginx).
- `shutdown()` — корректная остановка при завершении бота (вызывается в `bot.main()`).
- `find_max_channel` — поиск канала для `/maxchannel`.

## Проверки

- [tests/test_mirror.py](../../tests/test_mirror.py), [tests/test_mirror_regressions.py](../../tests/test_mirror_regressions.py)
- [tests/test_maxpost_handlers.py](../../tests/test_maxpost_handlers.py), [tests/test_sec_max.py](../../tests/test_sec_max.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
