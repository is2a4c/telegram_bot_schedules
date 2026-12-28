# `handlers/common.py` — вход, меню, обучение и служебные события

Базовый роутер пакета: команды `/start` и `/help`, главный экран списка команд,
раздел публикаций, экран «Как это работает», просмотр обучения и системные обработчики
групп и ошибок.

## Роутеры и FSM

В файле три роутера: `router` (личка и основные callback), `group_router`
(события групп и membership бота) и `fallback_router` (ошибки и необработанный текст в личке).

## Команды и callback

- `cmd_start` (`/start`, `/menu`):
  - в личке — привязка `tg_id` к карточке человека (`db.link_person`, с защитой от
    неоднозначной привязки по одному @нику в разных командах) и открытие меню команд;
  - в группе с deep-link параметром — привязка группы к команде (`handle_group_start`
    с проверкой прав запустившего).
- `cb_menu` (`menu`), `cb_howto` (`howto` — текст `HOWTO` с кратким руководством).
- `cb_publications` (`pub`) — раздел «📢 Пост в каналы» для тех, у кого `can_publish`.
- `cb_learn` (`learn`) и `cb_forget` (`learn:forget...`) — экран выученных весов команды
  (`learned_text`, `personal_priority_text`) и сброс обучения после подтверждения.
- `cmd_help` (`/help`) — краткая справка по командам.

## События групп и ошибки

- `on_bot_membership_changed` (`my_chat_member`) — бот добавлен в группу/канал или
  удалён: сохраняет/сбрасывает привязку чата и запоминает Telegram-канал для постов.
- `on_group_join` — бот или человек вступил в группу: диплинк-привязка через кнопку
  `group_link_url` (ссылка с `startapp`/`start` параметром, TTL ожидающего выбора 1800 с).
- `on_group_message` — сообщение в группе: обработка выбора группы/темы форума для
  команды и отслеживание активности.
- `on_error` (на `@router.errors()`, `@group_router.errors()`, `@fallback_router.errors()`) —
  логирует исключение и старается ответить на callback (`cb.answer`), чтобы кнопка не висела.
- `fallback` (личные сообщения вне других сценариев) — подсказывает кнопки или передаёт
  текст в разбор ответов (`assignments`).

## Проверки

- [tests/test_teams_common_handlers.py](../../tests/test_teams_common_handlers.py), [tests/test_bot_runtime.py](../../tests/test_bot_runtime.py)
- [tests/test_sec_handlers.py](../../tests/test_sec_handlers.py)

---

[← На главную](../../README.md#модули-проекта) · [Роутеры](handlers.md) · [Модули](README.md)
