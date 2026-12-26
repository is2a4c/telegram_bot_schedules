# Устройство проекта

Техническая карта для разработчиков и агентов. Пользовательские сценарии —
в [README.md](../README.md), команды проверок и соглашения — в
[development.md](development.md), эксплуатация — в
[deploy/README.md](../deploy/README.md).

## Рантайм

Бот работает как один asyncio-процесс. Точка входа — `main()` в `bot.py`:
инициализация SQLite, создание aiogram `Bot` и `Dispatcher`, запуск фоновых
задач и Telegram long polling. FSM хранит контекст открытых форм и выбранную
команду; долговременное состояние всегда находится в SQLite.

```text
Telegram update / MAX update
        ↓
app.py: единственные Bot и Dispatcher
        ↓
handlers/* или assignments.py: aiogram-роутер
        ├─ access.py: проверка прав и team_id
        ├─ scheduler.py / auto.py / mirror.py / max_post.py
        ├─ db.py → SQLite (WAL)
        └─ Telegram Bot API или MAX Bot API
```

Граф зависимостей направлен в одну сторону и не имеет циклов или ленивых импортов:
`app.py` создаёт ровно один `Bot` и `Dispatcher`; доменные модули не импортируют
`bot.py` и `handlers/*`. Точка входа `bot.py` регистрирует роутеры через
`handlers.setup_routers()` и запускает фоновые циклы.

## Модули

| Файл | Ответственность |
|---|---|
| `bot.py` | точка входа: регистрация роутеров, `main()`, heartbeat и фоновый цикл автопилота |
| `app.py` | единственные экземпляры `Bot`, `Dispatcher`, `AiohttpSession`, `PERSON_KEYBOARD`, `BOT_USERNAME` |
| `access.py` | права (`can_*`, `role_scope`), HTML-экранирование, `require_team` и `require_schedule_team` |
| `notifier.py` | отправка сообщений кураторам и участникам без бизнес-правил |
| `assignments.py` | личные вопросы и предложения (`polls`), быстрые ответы, отмена `confirmed`, кнопки поста (`pub:join:`/`pub:clean:`), `publish_schedule()`, `sync_published_schedule()` и `sync_service_sheet()` |
| `handlers/` | aiogram-роутеры экранов: `schedules`, `people`, `teams`, `autopilot`, `common`, `maxpost` |
| `config.py` | чтение env, таймауты, параметры обучения, `DEFAULT_ROLES` только для старта и миграций |
| `db.py` | схема SQLite, идемпотентные миграции, SQL-запросы и транзакции |
| `scheduler.py` | min-cost max-flow распределение слотов, ранжирование кандидатов, текст расписания |
| `auto.py` | автопилот (всегда включён): только ближайшее служение, автопубликация, реконсиляция поста и месячные отчёты |
| `notifications.py` | `local_now()` — единое текущее время в `NOTIFICATION_TIMEZONE`, и дневное окно отправок |
| `keyboards.py` | inline- и reply-клавиатуры без бизнес-логики |
| `max_post.py` | MAX Bot API и публикация поста о трансляции в Telegram и MAX |
| `mirror.py` | двустороннее зеркало каналов, защита от петли, MAX webhook/long polling |
| `seed.py`, `import_history.py` | разовая загрузка людей и импорт истории |
| `tests/` | изолированные тесты `unittest`; Telegram и MAX мокируются |
| `deploy/` | systemd, бэкапы, watchdog, сетевые утилиты, Xray и обновление сервера |

## Команды и доступ

Команда — корневая граница данных. Ростер, роли, навыки, расписания, назначения,
сигналы обучения и настройки относятся к конкретной команде. Некоторые связи идут
через `role_id` или `schedule_id`, поэтому наличие `team_id` в
конкретной таблице не является обязательным.

Права проверяются в `bot.py`:

- суперадмин из `ADMINS` управляет всеми командами;
- куратор команды управляет своей командой;
- куратор роли управляет только своими ролями;
- редактор глобально управляет постами в каналы и не получает доступ к командам.

Для callback с датой `require_schedule_team()` берёт `team_id` из кнопки и
повторно проверяет доступ: FSM после перезапуска или переключения команды не
является источником прав. Пустой `ADMINS` означает отсутствие суперадминов.

## SQLite

Схема находится в `db.SCHEMA`, порядок миграций — в `db.init()`. Каждый запрос
использует отдельное соединение с foreign keys, WAL и `busy_timeout=15000`.
Перед коммитом миграции проверяют существующие колонки и перестраивают старые
таблицы без потери данных.

Основные группы таблиц:

- `teams`, `roles`, `role_curators` — команды и их роли;
- `people`, `skills` — ростер и уровень навыка: ответственный или стажёр;
- `schedules`, `assignments`, `declines` — расписание, назначения (`kind` = `responsible` или `trainee`), отказы;
- `published_posts` — все копии поста расписания по площадкам (`platform` = `tg` или `max`, `chat_id`, `message_id`), которые бот правит на месте; поля `sheet_chat_id`/`sheet_message_id` в `schedules` — единственный автообновляемый лист расписания;
- `polls`, `deferred_questions` — дополнительные предложения кандидатам и отложенные сообщения;
- `signals` — ручные правки, подтверждения и отказы для обучения;
- `settings`, `app_settings` — настройки команды и приложения;
- `mirror_map`, `editors` — защита зеркала от повторов и глобальные редакторы.

## Расписание, назначения и публикация

Жизненный цикл `schedules.status`: `reserved` → `draft` → `polling` → `ready` → `published`.
Слоты: `UNIQUE(schedule_id, role, kind, slot)` с независимой нумерацией `responsible` и `trainee`.
Тип совмещения роли задаётся флагом `roles.combine` (0 — обычная основная, 1 — совмещаемая дополнительная). Никаких специальных ключей ролей или `kind` нет: любая роль, включая роль с названием «Уборка», может быть `combine = 1`. Совмещаемые роли не конфликтуют в `busy_conflict` и `busy_people`, не требуют навыка, не имеют стажёров, не сбрасываются `_clear_provisional`, не входят в `service_gaps`/`service_streaks` основных ролей и не считаются в `missing` `auto_assign_responsible` (публикация не блокируется пустой совмещаемой ролью). Для combine-ролей `slots` — начальное число мест при сборке, а записаться дополнительно можно и сверх него. Миграция в `db.init()` (`_normalize_legacy_kinds`) идемпотентно переводит старые строки `kind='clean'` в `assignments` и `polls` в `responsible` со сдвигом `slot` при коллизии UNIQUE; перевод роли в `combine=1` (`db.toggle_role_combine`) аналогично переводит её `trainee`-назначения в `responsible`.

**Один ближайший день.** `scheduler.nearest_service_date()` возвращает одну ближайшую дату из `service_days`
(включая сегодня). `auto.py` работает только с этой датой; будущие расписания, брони и их статусы автопилот не меняет.
Флаги `auto_enabled` и `auto_publish` в `auto.py` не читаются: автопилот и автопубликация всегда включены.

**Приоритет.** Балл кандидата: `gap·100 − 350·streak − 250 (при gap=0) + LEARN_INFLUENCE·learned·20`.
Серия пропусков и серия подряд считаются функциями `db.service_gaps` и `db.service_streaks` по опубликованным
расписаниям. `learned_scores` учитывает только сигналы с датой `<= дата служения`; `add_signal` дедуплицирует
сигналы по ключу даты и смене `confirm`/`decline`. Кандидаты для куратора (`manual_candidates`) для основных ролей дополнительно
включают стажёров роли и остальных свободных активных людей команды. Для совмещаемых ролей (`combine = 1`)
пул — все активные люди команды без требования навыка, а порядок — по `db.role_gaps(team_id, role_key, iso_date)`
(сколько опубликованных дат прошло с последнего участия именно в этой роли).

**Атомарная сборка.** `build_draft()` считает целевой набор в памяти и применяет его одной транзакцией
`db.sync_draft_assignments()` (`BEGIN IMMEDIATE` + `INSERT ... ON CONFLICT DO UPDATE`), сохраняя `id`, `asked_at` и `message_id`
у защищённых строк (бронь, `confirmed`, ручные `source != 'auto'` и уже спрошенные при `keep_confirmed=True`).
Статус расписания `build_draft()` не меняет. `place_person()` сохраняет `id` строки слота и закрывает чужие `pending`-опросы
этого слота только при записи `confirmed` на другого человека. `apply_change_person()` при `was == pid` сохраняет статус
и `reserved`, а при замене снимает отказ куратором и закрывает чужие опросы слота.

**Ответ на кнопки без «игнора».** В `on_answer` и `on_poll_answer` блок `answer_lock` охватывает **только синхронные вызовы SQLite**
(ни одного сетевого `await` внутри). Сразу после выхода из блокировки вызывается `cb.answer()`, затем — защищённая
перерисовка сообщения (`_safe_edit_message` с резервной отправкой текста при ошибке `edit_text`) и изолированные `try/except`
побочные действия. Повторный `yes` по `confirmed` идемпотентен (показывает «Ты уже записан ✅» без нового сигнала).
«Не смогу» снимает и `pending`, и `confirmed`; при нескольких открытых пунктах бот шлёт кнопки выбора `cans:`. `on_error`
зарегистрирован на `common.router`, `group_router` и `fallback_router` и всегда пытается ответить на callback.

**Кнопки в посте и люди без ЛС.** Под постом стоят кнопки `pub:join:<id>` и `pub:clean:<id>` (и такие же callback-кнопки в MAX).
`_volunteer_db()` пишет запись синхронно под локом, `answerCallbackQuery` отправляется первым сетевым вызовом, затем
`_run_volunteer_plan()` обновляет посты, лист и уведомляет людей. Для TG неизвестный `tg_id` создаёт строку `people` в команде
или привязывает `tg_id` к строке с тем же свободным `username` (`upsert_passive_person`); при закрытом ЛС запись в слот сохраняется.
В MAX (`handle_schedule_callback(platform="max")`) человек сопоставляется по `@username` или единственному точному имени в команде;
MAX `user_id` не записывается в `people.tg_id`. `mirror.py` обрабатывает `message_callback` с дедупом по `callback_id` и вызывает
`handle_schedule_callback` и `MaxClient.answer_callback`.

**Публикация и синхронизация во всех источниках.** `publish_schedule()` под `_publish_lock` вызывает `auto_assign_responsible()`
(глобальный min-cost max-flow по нефиксированным ответственным слотам, затем повышение свободных стажёров этой роли). При `missing`
новые посты не ставятся, куратор уведомляется один раз; список автоподтверждённых к уведомлению хранится в `app_settings` до успеха.
При успехе пост ставится в `publish_chat` и MAX-канал (если настроены) и регистрируется в `published_posts`; каждому участнику уходит
одно сообщение после постановки постов. Отправки и ретраи 429 выполняются через `notifier.send_with_retry` и лимитер/ретраи `MaxClient`.

`sync_published_schedule()` правит существующие сообщения из `published_posts` под `_publish_lock`. Сравнение идёт по снапшоту с
полем `rendered_text` — итоговым текстом поста. Если снапшот не изменился и прошлых ошибок правки нет, лишних API-вызовов нет.
При ошибке правки (включая `message to edit not found`) **новый пост не создаётся**: куратор предупреждается один раз на причину ошибки,
остальные площадки обновляются. На уже опубликованном расписании `publish_schedule()` запускает ту же синхронизацию и доставляет пост
на новые площадки, которые ещё ни разу его не получали. Зеркало пропускает TG-сообщения из `published_posts`. Лист служения
(`service_sheet_text` + `sync_service_sheet`) живёт в одном сообщении и редактируется на месте — фоновые задачи новые листы не шлют.
SQLite — единственный источник истины, обратного чтения постов нет.

## Фоновые задачи

`main()` запускает и хранит сильные ссылки в `bg_tasks`:

- `background_loop()` — выполняет тело цикла сразу при старте (не ожидая 30 минут после перезапуска), затем спит `REMIND_CHECK_MINUTES`:
  отложенные вопросы, напоминания, эскалация молчания и `auto.tick()`;
- `heartbeat_loop()` — раз в минуту проверяет связь с Telegram и обновляет heartbeat-файл (используется в health-check `update.sh`);
- `mirror.poll_max()` или `mirror.start_webhook()` — приём MAX-обновлений (вебхук включается только с валидным `MAX_WEBHOOK_SECRET`).
  В polling-режиме `poll_max` — единственный потребитель `/updates`; `/maxchannel` получает `bot_added` через `asyncio.Future` от него.

Автоматические отправки ограничены окном `notifications.sending_allowed()` (окна через полночь поддерживаются; naive `now` трактуется
как время в `NOTIFICATION_TIMEZONE`). При остановке `main()` отменяет и дожидается `bg_tasks` и webhook worker, вызывает
`await mirror.shutdown()` и очищает webhook-runner. Внутренние задачи зеркала держатся в сильном множестве `_bg_tasks`.

## Где вносить изменения

| Задача | Основные файлы | Проверка |
|---|---|---|
| Новый экран или сценарий | `handlers/<область>.py`, `keyboards.py` | сценарий handler с правами и повторным callback |
| Алгоритм расписания | `scheduler.py` | `tests/test_scheduler_extra.py`, `tests/test_responsible_scheduling.py` |
| Назначения, эскалация и публикация | `assignments.py`, `handlers/schedules.py`, `db.py` | `tests/test_assignment_workflow.py`, `tests/test_polls.py` |
| Автопилот и отчёты | `auto.py`, `handlers/autopilot.py` | `tests/test_auto_timing.py`, `tests/test_reports.py` |
| Схема или SQL | `db.py` | миграция на старой и временной БД, тесты затронутой области |
| Напоминания | `notifications.py`, `assignments.py` | `tests/test_notifications.py` |
| MAX и зеркало | `max_post.py`, `mirror.py`, `handlers/maxpost.py` | `tests/test_max_post.py`, `tests/test_mirror.py` |
| Права редакторов | `access.py`, `handlers/maxpost.py`, `db.py` | `tests/test_editors.py` |
| Приоритет людей | `handlers/teams.py`, `db.py` | `tests/test_priority.py` |

При добавлении env-настройки обнови `config.py` и `.env.example`; значения по
умолчанию не дублируй в других документах. При изменении поведения обнови
пользовательский сценарий в `README.md` и профильный тест. При изменении
архитектуры обнови этот файл, а не копию схемы в `AGENTS.md` или `README.md`.
