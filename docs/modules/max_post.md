# `max_post.py` — клиент MAX Bot API и посты о трансляциях

Клиент HTTP API мессенджера MAX и низкоуровневая публикация поста с картинкой и
ссылками на видеоплатформы. Сценарии интерфейса живут в `handlers/maxpost.py`,
зеркало каналов — в `mirror.py`.

## Что внутри

### Ссылки и тело поста

- `PROVIDERS` / `ORDER` / `TITLES` — три платформы: `youtube`, `rutube`, `vk`.
  Порядок ввода ссылок не важен, площадка определяется по домену.
- `detect_provider(url)` — распознаёт YouTube, RuTube или VK Видео (до трёх ссылок).
- `link_rows(links)`, `keyboard(links)`, `message_body(...)` — inline-кнопки ссылок
  и JSON-тело сообщения MAX; при `links_in_text=True` ссылки выводятся прямо в текст.
- `split_message(text)` — разбиение длинного текста под лимиты площадки.

### `MaxClient`

Асинхронный клиент на `aiohttp` с ограничителем частоты (`RATE_LIMIT_INTERVAL` ≈ 0.55 с),
ретраями, поддержкой CA-сертификата (`MAX_CA_FILE`, нужен для `platform-api2.max.ru`)
и методами Bot API:

- отправка и редактирование сообщений (текст, вложения, клавиатура) и ответ на callback
  (`answer_callback`);
- загрузка изображений и других вложений: `POST /uploads` → скачивание/загрузка файла →
  ожидание готовности вложения (`ATTACHMENT_NOT_READY_DELAYS` и исключение
  `MaxAttachmentNotReady`). Хосты URL загрузки проверяются по белому списку
  `UPLOAD_ALLOWED_DOMAINS` (`max.ru`, `okcdn.ru`, `mycdn.me`) и loopback — защита от SSRF;
- получение обновлений `GET /updates` и подписки вебхука (`POST /subscriptions`, список
  подписок, удаление), получение информации о боте и чатах.

### Функции верхнего уровня

- `publish(token, api_url, chat_id, text, links, image=..., ...)` — публикация поста
  картинкой с подписью и кнопками. Если MAX не принял клавиатуру или картинку — пост
  уходит повторно с ссылками в тексте.
- `find_channel(token, api_url, timeout=60, ca_file='')` — ожидает событие `bot_added`
  при повторном добавлении бота в канал (используется `/maxchannel` без аргументов).

## Связи

- Внешние зависимости: только `aiohttp` (и стандартная библиотека); `db` и `config`
  напрямую не импортирует — параметры передаются аргументами.
- Используется в `handlers/maxpost.py`, `mirror.py` и `assignments.py` (правка старых MAX-постов).

## Проверки

- [tests/test_max_post.py](../../tests/test_max_post.py), [tests/test_max_extra.py](../../tests/test_max_extra.py)
- [tests/test_sec_max.py](../../tests/test_sec_max.py) — безопасность вебхука, загрузок и привязки личности.

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
