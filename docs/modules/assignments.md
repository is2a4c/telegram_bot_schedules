# `assignments.py` — назначения, вопросы и публикация

Самый большой доменный модуль: личные вопросы и предложения кандидатам, ответы
людей, замены, кнопки под постом, итоги после начала и синхронизация опубликованных постов.

## Главный UX-инвариант

Ответ `cb.answer()` уходит в Telegram **первым сетевым вызовом** сразу после короткой
синхронной записи в SQLite. Под `answer_lock` — только SQLite-вызовы без сетевых
`await`. Правки постов, рассылки и поиск замены идут после ответа и не мешают ему.

## Основные части

### Вопросы и предложения

- `ask_person`, `ask_everyone` — личный вопрос назначенному и массовый опрос по `pending`.
- `poll_keyboard`, `send_poll`, `offer_candidate` — предложение слота кандидату сверх
  основного назначения (`polls`); `close_person_poll`, `close_role_polls_if_staffed`.
- `ask_next_replacement` — цепочка замены при отказе: следующий кандидат роли.
  Уведомления кураторам о подтверждении, отказе, поиске замены и её невозможности
  различают вид слота: стажёр (`🌱 … (стажёр)` / «как стажёр», без тревоги `🚨` при
  отсутствии кандидатов — можно оставить без стажёра) и ответственный
  (`✅ … (ответственный)` / «как ответственный»; `🚨` явно про место ответственного
  и при наличии живого стажёра поясняет, что стажёр его не закрывает). Подтверждение
  стажёра при неподтверждённом ответственном добавляет «Ответственный на эту роль
  пока не подтверждён».
- `escalate_silent_assignments` — эскалация молчания через `ASSIGNMENT_SILENCE_HOURS`:
  человеку напоминание, куратору карточку кандидатов (`of:`).
- `run_reminders`, `send_reminder`, `send_poll_reminder`, `flush_deferred_questions` —
  повторные напоминания (до `REMIND_MAX`), хранение и доставка ночных вопросов.

### Ответы и кнопки поста (callback-префиксы)

- `ans:` — личный ответ на назначение: `on_answer` (повторный «Смогу» идемпотентен).
- `bq:` — `on_poll_answer`, ответ кандидата на предложение слота (первый согласный ответ
  закрывает конкурирующие предложения этого слота).
- `of:` — `cb_offer_candidate`, выбор куратором кандидата для предложения.
- `cans:` и `on_cant_pick` / `on_cant_serve` — выбор,
  с какого открытого вопроса человек снимает себя кнопкой «❌ Не смогу».
- `pub:join:` / `pub:clean:` — `on_post_volunteer` под постом в TG и MAX («🙋 Могу участвовать»).
  Общая логика для Telegram и MAX: `prepare_schedule_callback` (только SQLite),
  `run_volunteer_plan` (сетевая часть), `handle_schedule_callback`. В MAX личность
  сопоставляется строго по `max_user_id`. Принимается только для `published` и не
  начавшегося расписания.
- `try_text_confirmation` — текстовые «да», «+», «смогу», «ок» в личке.

### Итоги, публикация и синхронизация

- `review_attendance` — после начала (`service_started`) снимает кнопки поста и шлёт
  кураторам вопрос только по оставшимся `pending`. Отметки факта: `atd:`, `atb:`,
  `atm:`, `atr:`, `atp:` (`on_attendance_*`).
- `publish_schedule(schedule_id, notify_missing=True)` — публикация под `_publish_lock`:
  при пустом расписании собирает `build_draft(keep_confirmed=True)`, спрашивает `pending`
  без смены их статуса, публикует первичный пост **только в Telegram-чат команды**
  (`teams.group_chat_id`, читается через настройку `publish_chat`). Новые посты расписания
  в MAX не создаются. Без настроенного чата шлёт текст кураторам один раз.
- `sync_published_schedule` — правит существующие сообщения по `published_posts`
  (TG и ранее созданные MAX-посты через `max_post.MaxClient`). Снапшот включает статусы
  участников; при неизменном снапшоте лишних API-вызовов нет. Ошибка правки **не создаёт
  новый пост** — куратор предупреждается один раз на причину, остальные площадки обновляются.
- `sync_service_sheet` — правит единственный «📊 Лист служения» по `sheet_message_id`.
- `curator_confirm_assignment` — явное подтверждение за человека куратором с его
  видимой отметкой (вызывается кнопкой `cok:` из `handlers/schedules.py`).

## Связи

- Импортирует `access`, `app`, `config`, `db`, `keyboards`, `max_post`, `notifications`,
  `notifier`, `scheduler`.
- Используется в `bot.py` (фоновый цикл), `auto.py`, `mirror.py` (колбэки MAX) и `handlers/*`.

## Проверки

- [tests/test_assignment_workflow.py](../../tests/test_assignment_workflow.py), [tests/test_polls.py](../../tests/test_polls.py)
- [tests/test_confirm_regressions.py](../../tests/test_confirm_regressions.py), [tests/test_attendance_review.py](../../tests/test_attendance_review.py)
- [tests/test_notifications.py](../../tests/test_notifications.py), [tests/test_service_rules.py](../../tests/test_service_rules.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
