# Устройство проекта

Техническая карта для разработчиков и агентов. Пользовательские сценарии —
в [README.md](../README.md), справочник по каждому модулю — в
[modules/README.md](modules/README.md), команды проверок и соглашения — в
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

Нажатие на имя файла ведёт на подробную страницу модуля в [modules/](modules/README.md).

| Файл | Ответственность |
|---|---|
| [bot.py](modules/bot.md) | точка входа: регистрация роутеров, `main()`, heartbeat и фоновый цикл автопилота |
| [app.py](modules/app.md) | единственные экземпляры `Bot`, `Dispatcher`, `AiohttpSession`, `PERSON_KEYBOARD`, `BOT_USERNAME` |
| [access.py](modules/access.md) | права (`can_*`, `role_scope`), HTML-экранирование, `require_team` и `require_schedule_team` |
| [notifier.py](modules/notifier.md) | отправка сообщений кураторам и участникам без бизнес-правил |
| [assignments.py](modules/assignments.md) | личные вопросы и предложения (`polls`), быстрые ответы, отмена `confirmed`, кнопки поста (`pub:join:`/`pub:clean:`), `publish_schedule()`, `sync_published_schedule()` и `sync_service_sheet()` |
| [handlers/](modules/handlers.md) | aiogram-роутеры экранов: [schedules](modules/handlers-schedules.md), [people](modules/handlers-people.md), [teams](modules/handlers-teams.md), [autopilot](modules/handlers-autopilot.md), [common](modules/handlers-common.md), [maxpost](modules/handlers-maxpost.md) |
| [config.py](modules/config.md) | чтение env, таймауты, параметры обучения, `DEFAULT_ROLES` только для старта и миграций |
| [db.py](modules/db.md) | схема SQLite, идемпотентные миграции, SQL-запросы и транзакции |
| [scheduler.py](modules/scheduler.md) | min-cost max-flow распределение слотов, ранжирование кандидатов, текст расписания |
| [auto.py](modules/auto.md) | автопилот (всегда включён): только ближайшее служение, автопубликация, реконсиляция поста и месячные отчёты |
| [notifications.py](modules/notifications.md) | `local_now()` — единое текущее время в `NOTIFICATION_TIMEZONE`, и дневное окно отправок |
| [keyboards.py](modules/keyboards.md) | inline- и reply-клавиатуры без бизнес-логики |
| [max_post.py](modules/max_post.md) | клиент MAX Bot API и публикация поста о трансляции в Telegram и MAX |
| [mirror.py](modules/mirror.md) | двустороннее зеркало каналов, защита от петли, MAX webhook/long polling |
| [seed.py](modules/seed.md), [import_history.py](modules/import_history.md) | разовая загрузка людей и импорт истории |
| [docker_entrypoint.py](modules/docker_entrypoint.md) | владелец тома `/data` и сброс привилегий до uid 10001 в Docker |
| `tests/` | изолированные тесты `unittest`; Telegram и MAX мокируются |
| [deploy/](../deploy/README.md) | systemd, бэкапы, watchdog, сетевые утилиты, Xray и обновление сервера |

## Команды и доступ

Команда — корневая граница данных. Ростер, роли, навыки, расписания, назначения,
сигналы обучения и настройки относятся к конкретной команде. Некоторые связи идут
через `role_id` или `schedule_id`, поэтому наличие `team_id` в
конкретной таблице не является обязательным.

Права проверяются в `access.py` и `handlers/*`:

- суперадмин из `ADMINS` управляет всеми командами;
- куратор команды управляет своей командой (включая добавление людей в ростер);
- куратор роли управляет только своими ролями (просмотр ростера и слотов, навыки своих ролей, но не добавление людей в команду);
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
- `published_posts` — все копии поста расписания по площадкам (`platform` = `tg` или `max`, `chat_id`, `message_id`), которые бот правит на месте; поля `sheet_chat_id`/`sheet_message_id` в `schedules` — единственный автообновляемый лист расписания. Новые посты создаются только в Telegram (`publish_chat` команды); записи `max` остаются только от ранее опубликованных постов, потому что `max_channel_id` — канал зеркала и постов редакторов;
- `polls`, `deferred_questions` — дополнительные предложения кандидатам и отложенные сообщения;
- `signals` — ручные правки, подтверждения и отказы для обучения;
- `settings`, `app_settings` — настройки команды и приложения; конфликтные
  `publish_chat*` старых баз сохраняются как неактивный архив до ручного разбора;
- `mirror_map`, `editors` — защита зеркала от повторов и глобальные редакторы.

## Расписание, назначения и публикация

Жизненный цикл `schedules.status`: `reserved` → `draft` → `polling` → `published`.
Слоты: `UNIQUE(schedule_id, role, kind, slot)` с независимой нумерацией `responsible` и `trainee`.
`UNIQUE(team_id, date)` хранит одно расписание команды на дату. Набор ролей и число мест полностью
настраиваются в `roles`; обычные роли имеют навыки и стажёров, `combine=1` задаёт произвольную
дополнительную роль без навыков и стажёров, совместимую с обычной в тот же день.

**Ближайший день и один таймер.** `scheduler.nearest_service_date()` пропускает уже начавшуюся дату;
если время начала не задано, используется `00:00`.
В окне `lead_days` `auto.create_due_schedules()` собирает, опрашивает и сразу публикует расписание;
`publish_hours` больше не используется. Команда без ролей не публикует пустой пост, а при изменении
набора ролей уже опубликованное расписание пересобирается с сохранением ответов. Публикация и итоги
работают круглосуточно, а личные вопросы сами откладываются до дневного окна.

**Приоритет.** Балл основной роли: `gap·100 − 350·streak − min(50, total) − 250 (при gap=0) + мягкий learned`.
`gap`, `streak`, `total` вычисляются из опубликованных основных расписаний. При нехватке ответственных
используются запланированные стажёры роли, затем свободные кураторы с навыком. Статус автоподбора всегда
`pending`, автоподтверждения нет. Для произвольной совмещаемой роли кандидаты выбираются из всего
активного ростера по `role_gaps` этой роли; занятость в обычной роли не мешает назначению.

**Атомарная сборка.** `build_draft()` считает целевой набор в памяти и применяет его одной транзакцией
`db.sync_draft_assignments()` (`BEGIN IMMEDIATE` + `INSERT ... ON CONFLICT DO UPDATE`), сохраняя `id`, `asked_at` и `message_id`
у защищённых строк (бронь, `confirmed`, ручные `source != 'auto'` и уже спрошенные при `keep_confirmed=True`).
Статус расписания `build_draft()` не меняет. `place_person()` сохраняет `id` строки слота и закрывает чужие `pending`-опросы
этого слота только при записи `confirmed` на другого человека. `apply_change_person()` при `was == pid` сохраняет статус
и `reserved`, а при замене снимает отказ куратором и закрывает чужие опросы слота.

**Ответ на кнопки без «игнора».** В `on_answer` и `on_poll_answer` блок `answer_lock` охватывает **только синхронные вызовы SQLite**
(ни одного сетевого `await` внутри). Сразу после выхода из блокировки вызывается `cb.answer()`, затем — защищённая
перерисовка сообщения и изолированные побочные действия. При сетевом таймауте новое DM не создаётся:
правка могла уже примениться; резервная отправка допустима только при явно недоступном старом сообщении.
Повторный `yes` по `confirmed` идемпотентен (показывает «Ты уже записан ✅» без нового сигнала).
«Не смогу» снимает и `pending`, и `confirmed`; при нескольких открытых пунктах бот шлёт кнопки выбора `cans:`. `on_error`
зарегистрирован на `common.router`, `group_router` и `fallback_router` и всегда пытается ответить на callback.

**Кнопки в посте и люди без ЛС.** Под постом стоит кнопка `pub:join:<id>` (и такая же callback-кнопка в MAX);
старые `pub:clean:<id>` поддерживаются для совместимости с ранее опубликованными постами.
`_volunteer_db()` пишет запись синхронно под локом, `answerCallbackQuery` отправляется первым сетевым вызовом, затем
`_run_volunteer_plan()` обновляет посты, лист и уведомляет людей. Для TG неизвестный `tg_id` создаёт строку `people` в команде
или привязывает `tg_id` к строке с тем же свободным `username` (`upsert_passive_person`); при закрытом ЛС запись в слот сохраняется.
В MAX (`platform="max"`) человек сопоставляется строго по серверному `max_user_id` (`people.max_user_id`, частичный UNIQUE-индекс);
по `@username` или имени в MAX никто не сопоставляется, `max_user_id` не пишется в `people.tg_id` и `people.username`.
Неизвестный `max_user_id` заводит отдельную строку через `upsert_passive_max_person` в `team_id` расписания; явная привязка к существующей
карточке — через `db.set_person_max_user_id(person_id, max_user_id)`. Отклик по `pub:` принимается только для `status = 'published'`
и не начавшегося расписания; если кнопка передала `chat_id`/`message_id`, они сверяются с `published_posts`.
В `mirror.py` `message_callback` обрабатывается через `prepare_schedule_callback()` (только SQLite под `answer_lock`), затем сразу
`mirror_add('max_cb', ...)` и `MaxClient.answer_callback`, и только после этого сетевой `run_volunteer_plan()`.
`link_person` при глобальном `/start` не привязывает по @нику, если свободные карточки с этим ником есть в разных командах;
`_merge_people_in` запрещает слияние карточек разных команд.

**Публикация и синхронизация во всех источниках.** `publish_schedule()` под `_publish_lock` при необходимости
вызывает `build_draft()` только для совсем несобранного расписания, спрашивает всех `pending` через
`ask_everyone()`, не меняет их статус и не блокирует пост вакансиями.
Пост один раз создаётся при первой публикации ещё не начавшегося служения только в едином
Telegram-чате команды `teams.group_chat_id` (читается через `get_setting(team_id, "publish_chat")`,
для форума учитывается `publish_thread_id`) и регистрируется в `published_posts`. Новые посты
расписания в MAX не создаются: `MaxClient` правит только уже зарегистрированные MAX-копии из
`published_posts`. TG-версия содержит HTML-упоминания `tg://user?id=...`, MAX и внутренние
карточки — обычный текст.
Отправки и ретраи 429 выполняются через `notifier.send_with_retry` и лимитер/ретраи `MaxClient`.

**Итоги.** `service_started()` блокирует изменения плана, старые ответы и запись по кнопке. `review_attendance()`
снимает кнопки существующего поста и отправляет кураторам вопрос только о `pending` и только для служений
не старше 30 дней (`ATTENDANCE_PROMPT_MAX_AGE_DAYS`, `_attendance_prompt_due`). Существующие посты и старые ЛС
можно редактировать независимо от возраста. Участники после начала сообщений не получают. `atd:`/`atm:`/`atr:`/`atp:` позволяют
куратору отметить факт, отказ или фактическую замену; эти изменения обновляют историю и существующий пост. В посте остаются
только реально служившие, несостоявшийся слот отображается как вакансия; «Не служил» отдельно учитывается в месячном отчёте.
Подтверждённых заранее бот повторно не спрашивает.

`sync_published_schedule()` правит существующие сообщения из `published_posts` под `_publish_lock` и никогда не создаёт
новых сообщений (даже если посты старого расписания не зарегистрированы в `published_posts`). Снапшот хранит
`status` участников и оба представления (`rendered_text`, `rendered_html`), поэтому `pending → confirmed` тоже
обновляет пост. Если снапшот не изменился и прошлых ошибок правки нет, лишних API-вызовов нет.
При ошибке правки (включая `message to edit not found`) **новый пост не создаётся**: куратор предупреждается один раз на причину ошибки,
остальные площадки обновляются. На уже опубликованном расписании `publish_schedule()` запускает ту же синхронизацию, но отсутствие
записи о посте или новой площадки никогда не является основанием для отправки. Дополнительно `_send_initial_tg_post()`
отказывается отправлять первичный пост после начала служения (`service_started()`). Зеркало пропускает TG-сообщения из
`published_posts`. Лист служения (`service_sheet_text` + `sync_service_sheet`) живёт в одном сообщении и редактируется на месте —
фоновые задачи новые листы не шлют. SQLite — единственный источник истины, обратного чтения постов нет.

## Фоновые задачи

`main()` запускает и хранит сильные ссылки в `bg_tasks`:

- `background_loop()` — выполняет тело цикла сразу при старте (не ожидая 30 минут после перезапуска), затем спит `REMIND_CHECK_MINUTES`:
  отложенные вопросы, напоминания, эскалация молчания и `auto.tick()`;
- `heartbeat_loop()` — раз в минуту проверяет связь с Telegram и обновляет heartbeat-файл (используется в health-check `update.sh`);
- `mirror.poll_max()` или `mirror.start_webhook()` — приём MAX-обновлений (вебхук включается только с валидным `MAX_WEBHOOK_SECRET`).
  В polling-режиме `poll_max` — единственный потребитель `/updates`; `/maxchannel` получает `bot_added` через `asyncio.Future` от него.

Автоматические личные отправки ограничены окном `notifications.sending_allowed()`; публикация, правка постов,
блокировка и итоги этим окном не блокируются. При остановке `main()` отменяет и дожидается `bg_tasks` и webhook worker, вызывает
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
