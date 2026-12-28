# `handlers/autopilot.py` — настройки автопилота и чата

Небольшой роутер экрана «⚙️ Настройки» команды. Автопилот и автопубликация здесь
не выключаются — настраиваются только параметры сборки и единый чат команды/публикации.

## Что внутри

- `auto_text(team_id)` — сводка настроек: дни события, время начала (или `00:00` по умолчанию),
  единый срок `lead_days` и текущий чат команды (`publish_chat_title`).
- `cb_auto` (`auto`) — открыть экран настроек команды (`kb.team_settings_menu`).
  Доступен только с полным правом управления командой (`require_team` без
  `role_curator_ok`).
- `cb_auto_set` (`a:...`) — изменение параметра:
  - `a:days` (выбор экрана дня) и `a:day:<0..6>` — главный день недели события
    (`db.set_main_service_day`);
  - `a:lead` (меню 1, 2, 3, 4, 5, 7, 10 дней) и `a:lead:<N>` — `lead_days` от 0 до 30 дней
    (за сколько дней до события собирать и публиковать);
  - `a:chat` — открыть выбор чата (`open_chat_picker`); `a:chat:clear` — отвязать чат
    (`db.set_team_group(team_id, None, None)` и очистка темы);
  - `a:toggle`, `a:pub` — попытка выключить автопилот/публикацию игнорируется: выставляются
    `'1'` с ответом «Автопилот и автопубликация всегда включены»;
  - `a:hours` — ответ «Отдельного таймера публикации больше нет».
  После сохранения дня или `lead_days` вызывается `render_settings(..., apply_auto=True)` →
  `auto.create_due_schedules(team_id)`, поэтому настройки применяются сразу, а не при
  следующем фоновом проходе. Время начала задаётся в карточке команды (`handlers/teams.py`,
  `ServiceTimeForm`).
- `open_chat_picker` — список групп/диплинк для выбора или создания группы команды и
  подсказка для форума (написать любое сообщение в нужной теме, чтобы бот выбрал её).

## Связи

- Вызывается из `handlers/teams.py` (карточка команды и раздел настроек).
- Использует `access`, `auto`, `db`, `keyboards`, `handlers.common` (`clear_pending_for_user`).

## Проверки

- [tests/test_people_autopilot_handlers.py](../../tests/test_people_autopilot_handlers.py), [tests/test_auto_timing.py](../../tests/test_auto_timing.py)
- [tests/test_ui_simplification.py](../../tests/test_ui_simplification.py)

---

[← На главную](../../README.md#модули-проекта) · [Роутеры](handlers.md) · [Модули](README.md)
