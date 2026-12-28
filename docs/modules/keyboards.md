# `keyboards.py` — клавиатуры без бизнес-логики

Собирает inline- и reply-клавиатуры для всех экранов. Только форматирование кнопок
и `callback_data`: решения и проверки прав принимаются в обработчиках и `access.py`.

## Основные группы билдеров

- **Базовые**: `btn` (`InlineKeyboardButton` с callback_data), `back`, `cancel_to`,
  `cancel_add`, `WEEKDAYS`, `WEEKDAYS_FULL`, `KIND_CODES` (`r` = responsible, `t` = trainee).
- **Личные ответы**: `ask_keyboard` (кнопки «Смогу / Не смогу» по `assignment_id`).
- **Ростер и люди**: `roster`, `person` (цикл навыка — → ✅ ответственный → 🌱 стажёр),
  `skill_state`, `skills_short`, `label`, `person_role_curators`, `delete_confirm`.
- **Команды и роли**: `teams_menu`, `team_card` (📅 Расписание, 👥 Команда, ⚙️ Настройки),
  `team_settings_menu`, `roles_menu`, `role_form_cancel`, `role_delete_confirm`,
  `curator_form_cancel`, `team_delete_confirm`, `role_curators_menu`, `role_curators_of`,
  `service_time_menu`, `service_time_clear_confirm`.
- **Расписания и слоты**: `schedules_menu`, `history_menu`, `schedule_card`, `sheet_markup`,
  `open_schedule`, `slots_menu`, `candidates_menu`, `trainee_candidates_menu`,
  `offer_candidates`, `publish_prompt`, `schedule_delete_confirm`, `upcoming_dates`,
  `scheduler_date_label`, `reservation_slots`, `reservation_candidates`,
  `booking_dates_menu`, `learned_menu`, `forget_confirm`.
- **Автопилот**: `auto_menu`, `days_menu`, `choice_menu` (универсальный выбор числа/значения).
- **Публикации и редакторы**: `publications_menu`, `editors_menu`, `maxpost_cancel`,
  `maxpost_draft`.

## Инварианты

- `callback_data` Telegram — не длиннее 64 байт (поэтому в кнопках ключи/коды ролей и
  короткие префиксы `sc:`, `cs:`, `tm:` и т.д., а не длинные русские строки).
- `keyboards.py` читает `db` и форматирование `scheduler`, но не меняет данные.

## Проверки

- [tests/test_keyboards.py](../../tests/test_keyboards.py), [tests/test_ui_simplification.py](../../tests/test_ui_simplification.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
