# `handlers/schedules.py` — карточка расписания, слоты и лист

Экран «📅 Расписание»: открывает ближайшую ещё не начавшуюся дату, показывает состав,
позволяет собрать/пересобрать, изменить слоты, назначить брони на будущее, опубликовать
пост и управлять итогами. После начала события план заблокирован.

## Карточка и действия

- `cb_sched` (`sched`) — ближайшая дата через `show_nearest_card` (`nearest_service_date`).
- `cb_history` (`history`) — список дат/истории расписаний; `cb_sheet_nearest` (`sh_nearest:`).
- `cb_card` (`sc:`) — карточка конкретной даты (`card_text`, `card_view`, `show_card`).
  `full=True` для куратора команды/суперадмина, `False` (только свои роли и просмотр)
  для куратора роли.
- Описание события: `cb_edit_description` и `on_schedule_description` (FSM `ScheduleDescription`).
- `cb_make` (`mk:`) — собрать или «🔄 Пересобрать» через `scheduler.build_draft`:
  подтверждённые, брони и уже заданные вопросы сохраняются, опубликованный пост правится на месте.
- `cb_ask_all` (`as:`) — «Спросить всех»: повторные вопросы уже спрошенным не дублируются.
- `cb_remind` (`rm:`) — «🔔 Напомнить»: запуск эскалации молчащих и напоминаний с обновлением карточки.
- `cb_publish` (`pb:`) — «Опубликовать» через `assignments.publish_schedule` (под постом
  кнопка «🙋 Могу участвовать», `pending` автоматически не подтверждаются).
- `cb_sheet` (`sh:`) и `open_sheet` — «📊 Лист»: создаётся один раз, дальше правится
  на месте по `sheet_message_id` (`sync_service_sheet`).
- `cb_delete` (`dl:`) — удаление расписания с подтверждением: удаляет его посты, лист
  и устаревшие вопросы (сообщения удаляются в чате при наличии прав).

## Ручное редактирование слотов и брони

- `cb_change` (`ch:`) и `cb_change_slot` (`cs:`) — экран мест роли и выбор действия со слотом.
  Для `pending` доступна явная кнопка «✅ Подтвердить <имя>» (`cok:`, `cb_curator_confirm` →
  `assignments.curator_confirm_assignment`), даже если личка человека закрыта.
- `cb_change_person` (`cp:`) и `apply_change_person` — назначение/замена/снятие человека
  в слоте. Повторный выбор того же человека (`was == pid`) не сбрасывает статус и бронь;
  замена снимает отказ куратором и закрывает чужие опросы слота.
- `cb_add_trainee` (`ta:`), `cb_add_trainee_person` (`tp:`) — добавление стажёра в роль
  (проверка `can_add_trainee` учитывает права на роль и не больше чем одну trainee-роль у человека).
- Брони на будущее: `cb_booking_menu` (`brm:`) и `cb_reservation` (`br:`, `bs:`, `bp:`) —
  выбор будущей даты и места, назначение с `reserved=1`.

## Проверки

- [tests/test_assignment_workflow.py](../../tests/test_assignment_workflow.py), [tests/test_confirm_regressions.py](../../tests/test_confirm_regressions.py)
- [tests/test_sec_schedules.py](../../tests/test_sec_schedules.py), [tests/test_e2e_schedule_flow.py](../../tests/test_e2e_schedule_flow.py)
- [tests/test_service_rules.py](../../tests/test_service_rules.py), [tests/test_attendance_review.py](../../tests/test_attendance_review.py)

---

[← На главную](../../README.md#модули-проекта) · [Роутеры](handlers.md) · [Модули](README.md)
