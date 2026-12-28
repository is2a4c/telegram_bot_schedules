# `db.py` — единственный слой SQL

Инкапсулирует схему SQLite, идемпотентные миграции и все запросы к базе. Другие
модули не пишут SQL сами — работают через функции `db.py`.

## Подключение и миграции

- `conn()` — отдельное соединение на операцию с включёнными foreign keys, режимом
  WAL и `busy_timeout=15000`.
- `init()` — создаёт таблицы из `SCHEMA` и выполняет миграции в порядке зависимостей:
  перестраивает старые таблицы без потери данных, проверяет существующие колонки,
  переносит единый чат в `teams.group_chat_id`, а конфликтные legacy-значения
  `publish_chat*` сохраняет как неактивный архив (`publish_chat_archived`).
- `DB_PATH` берётся из `config` и патчится в тестах (`patch.object(db, "DB_PATH", ...)`).

## Основные таблицы

| Таблица | Назначение |
|---|---|
| `teams`, `roles`, `role_curators` | команды, их роли (в т.ч. `combine`, `slots`) и кураторы ролей |
| `people`, `skills` | ростер (`tg_id`, `max_user_id`, `username`, `active`) и навыки (`responsible` / `trainee`) |
| `schedules`, `assignments`, `declines` | расписания, слоты (`kind`, `slot`, `status`, `reserved`) и отказы |
| `published_posts`, `polls`, `deferred_questions` | копии постов по площадкам, предложения кандидатам и отложенные сообщения |
| `signals` | ручные правки, подтверждения и отказы для мягкого обучения |
| `settings`, `app_settings` | настройки команды и глобальные флаги приложения (например, marker MAX polling) |
| `mirror_map`, `editors` | защита зеркала каналов от петель и глобальные редакторы постов |

## Группы функций

- **Команды и чаты**: `create_team`, `get_team`, `all_teams`, `rename_team`, `delete_team`,
  `set_team_curator`, `set_team_group` (одна группа — одна команда), `team_by_group`.
- **Роли и кураторы**: `roles_for_team`, `role_by_key`, `add_role`, `update_role`,
  `toggle_role_combine`, `delete_role`, `add_role_curator`, `remove_role_curator`,
  `role_curators`, `curated_roles`, `teams_with_curated_roles`.
- **Люди и навыки**: `add_person`, `add_person_by_tg_id`, `upsert_passive_person`,
  `upsert_passive_max_person`, `set_person_max_user_id`, `link_person`, `bind_tg_id`,
  `set_skill`, `skill_level`, `drop_skill`, `set_active`, `rename`, `delete_person`,
  `find_people`, `all_people`, `skills_of`, `skills_by_person`, `people_for_role`,
  `update_identity`, `set_person_max_user_id`.
- **История и приоритет**: `service_gaps`, `service_streaks`, `service_totals`,
  `role_gaps`, `people_service_stats`, `monthly_stats`, `add_signal`, `delete_signal`,
  `signals_for_role`, `clear_signals`.
- **Расписания и слоты**: `create_schedule`, `get_schedule`, `get_schedule_by_id`,
  `set_schedule_status`, `service_days`, `set_service_start`, `service_start_for`,
  `service_started`, `put_assignment`, `place_person`, `sync_draft_assignments`
  (атомарная синхронизация под `BEGIN IMMEDIATE`), `set_assignment_status`,
  `vacate_assignment`, `prune_*`, `assignments_of`, `busy_people`,
  `add_decline` / `remove_decline` / `declined_people`.
- **Публикация и опросы**: `add_published_post`, `published_posts`,
  `published_post_by_message`, `save_publication`, `update_published_snapshot`,
  `save_sheet_message`, `create_poll`,
  `poll_for`, `set_poll_status`, `defer_question`, `deferred_questions`,
  `pending_reminders`, `pending_escalations`, `mark_reminded`, `mark_escalated`.
- **Настройки, зеркало, редакторы**: `get_setting` / `set_setting` (для `publish_chat`
  читает `teams.group_chat_id`), `get_app_setting` / `set_app_setting`,
  `mirror_add` / `mirror_known` / `mirror_cleanup`, `all_editors` / `is_editor` /
  `add_editor` / `remove_editor`.

## Инварианты

- Человек состоит ровно в одной команде (`people.team_id`); слияние карточек разных
  команд запрещено (`_merge_people_in`).
- Привязка в MAX — строго по `max_user_id` (частичный UNIQUE-индекс); он не пишется
  в `tg_id` или `username`.

## Проверки

- Миграции и схема: [tests/test_db_cleaning_migration.py](../../tests/test_db_cleaning_migration.py)
- Безопасность SQL и команд: [tests/test_sec_db.py](../../tests/test_sec_db.py), [tests/test_sec_assignments.py](../../tests/test_sec_assignments.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
