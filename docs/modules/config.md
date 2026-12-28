# `config.py` — конфигурация из окружения

Читает переменные окружения, приводит их к нужным типам и задаёт безопасные
значения по умолчанию. Полный список с комментариями — [.env.example](../../.env.example).

## Что внутри

- **Telegram и доступ**: `BOT_TOKEN`, `ADMINS` (множество `int`; пустое значение —
  нет суперадминов), `PROXY_URL`, `POLLING_TIMEOUT` (15 с), `REQUEST_TIMEOUT` (25 с).
- **База и сервисные пути**: `DB_PATH` (`media_bot.db`), `HEARTBEAT_FILE`, `PUBLISH_CHAT_ID`
  (legacy-значение; актуальный чат хранится в `teams.group_chat_id`).
- **MAX**: `MAX_BOT_TOKEN`, `MAX_CHANNEL_ID`, `MAX_API_URL` (по умолчанию
  `https://platform-api.max.ru`), `MAX_CA_FILE`, параметры вебхука (`MAX_WEBHOOK_URL`,
  `MAX_WEBHOOK_SECRET` с проверкой формата `MAX_WEBHOOK_SECRET_RE`, `MAX_WEBHOOK_HOST`,
  `MAX_WEBHOOK_PORT`, `MAX_WEBHOOK_PATH`), `TG_POST_CHAT_ID`.
- **Напоминания и окно отправок**: `REMIND_AFTER_HOURS` (24), `REMIND_MAX` (1),
  `REMIND_CHECK_MINUTES` (30), `ASSIGNMENT_SILENCE_HOURS` (3), `NOTIFICATION_TIMEZONE`
  (`Europe/Moscow`), `NOTIFICATION_START_HOUR` (9), `NOTIFICATION_END_HOUR` (21).
- **Обучение**: `LEARN_HALF_LIFE_DAYS` (60), `LEARN_INFLUENCE` (0.7; `NaN`/бесконечность
  заменяются значением по умолчанию), `LEARN_WEIGHTS` (веса `manual_add`, `manual_remove`,
  `confirm`, `decline`).
- `Role` — dataclass описания роли (`key`, `emoji`, `title`, `slots`, `plural`); в БД
  дополнительно используется признак `combine`.
- `DEFAULT_ROLES` — стартовый набор только для миграций существующих баз и `seed.py`;
  новые команды создаются без ролей. Дни служений в env не хранятся — только в SQLite.
- `MONTHS_GEN`, `MONTHS_NOM` — названия месяцев для заголовков постов и отчётов.

## Правила

- Добавляя env-переменную, обновляй одновременно `config.py` и `.env.example`.
- Числа валидируются диапазоном через `_env_num`; значения `.env` не исполняются как shell.

## Проверки

- [tests/test_infra_config.py](../../tests/test_infra_config.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
