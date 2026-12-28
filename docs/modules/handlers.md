# `handlers/` — пакет aiogram-роутеров экранов

Пакет содержит обработчики Telegram-интерфейса (команды, callback-кнопки, ввод текста
и FSM-формы). Файл `handlers/__init__.py` определяет единую функцию `setup_routers(dp)`,
которая подключает роутеры в строгом порядке, важном для разрешения пересекающихся фильтров.

## Порядок регистрации (`setup_routers`)

Все роутеры разделов и роутер `assignments` вкладываются внутрь `common.router`
(`common.router.include_router(...)`), затем в `dp` добавляются по порядку:

1. `common.router` (внутри него, по порядку подключения):
   - `people.router` — ростер и навыки;
   - `teams.router` — команды, роли, кураторы, время события;
   - `schedules.router` — карточка расписания, слоты, лист, брони;
   - `autopilot.router` — настройки автопилота и чата команды;
   - `maxpost.router` — посты в каналы, редакторы, зеркало;
   - `assignments.router` — ответы на вопросы, кнопки поста, итоги.
2. `common.group_router` — события групп: привязка чата команды, вход/выход бота, посты каналов.
3. `common.fallback_router` — последний рубеж: `on_error` (всегда отвечает на callback)
   и `fallback` для личных сообщений вне сценариев.

На `common.router`, `group_router` и `fallback_router` регистрируется общий `on_error`,
поэтому исключение в любом роутере раздела логируется и не оставляет кнопку «висеть».

## Страницы роутеров

| Файл | Роутер и экраны |
|---|---|
| [handlers-common.md](handlers-common.md) | `common.py` — `/start`, `/help`, меню, обучение, привязка группы, ошибки |
| [handlers-teams.md](handlers-teams.md) | `teams.py` — карточка команды, роли, кураторы, настройки времени |
| [handlers-people.md](handlers-people.md) | `people.py` — ростер, навыки, стажёры, кураторские роли, добавление/удаление |
| [handlers-schedules.md](handlers-schedules.md) | `schedules.py` — расписание, пересборка, слоты, лист, бронь, публикация |
| [handlers-autopilot.md](handlers-autopilot.md) | `autopilot.py` — настройки автопилота, `lead_days` и привязка чата |
| [handlers-maxpost.md](handlers-maxpost.md) | `maxpost.py` — посты в TG/MAX, редакторы, настройка каналов и зеркала |

Общие правила для всех роутеров:

- перед действием проверяется доступ через `access.py` (`require_team`,
  `require_team_id`, `require_schedule_team`, `can_manage_role` и т.д.), а не только
  `team_id` из FSM;
- длинные операции с сетью не выполняются до `cb.answer()`;
- тексты интерфейса — на русском, динамические значения в HTML выводятся через `esc()`.

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
