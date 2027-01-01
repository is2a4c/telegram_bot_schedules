# `scheduler.py` — алгоритм сборки и текст расписания

Распределяет людей по слотам, считает приоритет из истории и формирует текст
поста, листа служения и подсказки для кураторов. Не отправляет сообщения в сеть.

## Сборка и приоритет

- `build_draft(team_id, iso_date, keep_confirmed=False)` — главная сборка:
  1. фиксирует брони, `confirmed` и защищённые ручные/спрошенные строки;
  2. закрывает обычные роли ответственными через глобальный `_MinCostFlow`
     (min-cost max-flow — универсальный кандидат не съедает слот там, где больше некому стоять);
  3. при нехватке повышает запланированных стажёров роли, затем подбирает свободных
     кураторов/людей с навыком (`manual_candidates`), а повышенные остаются `pending`;
  4. назначает стажёров (до одного на ответственного автоматически, без пустых строк);
  5. заполняет совмещаемые роли (`combine=1`) независимо, по давности участия в этой роли
     (`role_gaps`); занятость в обычной роли не мешает.
  Применение — одной транзакцией `db.sync_draft_assignments()`. Автоподбор всегда
  ставит `pending`, никогда `confirmed`.
- `rank_candidates` — ранжирование кандидатов роли с баллом
  `gap·100 − 350·streak − min(50, total) − 250 (при gap=0)` + мягкий вес обучения
  (`learned_scores`, полураспад `LEARN_HALF_LIFE_DAYS`, влияние `LEARN_INFLUENCE`).
- `auto_assign_responsible`, `open_slots`, `manual_candidates` — вспомогательные
  шаги автоподбора и ручного выбора кандидатов.
- `explain` — текстовое объяснение, почему человек выбран (отдых, нагрузка, навык).

## Даты и тексты

- `nearest_service_date(team_id, today=None)` — ближайшая ещё не начавшаяся дата из
  `service_days` (при пустом времени начала считается `00:00`).
- `service_started`, `parse_date`, `human_date`, `role_display`, `services_word`,
  `missed_services_text`.
- `render(schedule_id, draft=False, mentions=False)` — текст поста: `draft=True` для
  черновика/карточки, `mentions=True` для Telegram-версии с HTML-разметкой (жирные заголовок
  и названия ролей) и упоминаниями `tg://user?id=...`.
- `service_sheet_text(schedule_id)` — автообновляемый «📊 Лист служения»: кто стоит
  в роли (🔵), кто свободен (🟢), отказы, пропуски, серии и месячная нагрузка.
- `promotion_hints`, `learned_summary` — подсказки о стажёрах на повышение и сводка
  выученных весов.

## Связи

- Импортирует `config` (`Role`, `LEARN_*`), `db`, `notifications` (`local_now`).
- Используется в `assignments.py`, `auto.py`, `handlers/*` и `keyboards.py`.

## Проверки

- [tests/test_matching.py](../../tests/test_matching.py), [tests/test_priority.py](../../tests/test_priority.py)
- [tests/test_assignment_workflow.py](../../tests/test_assignment_workflow.py), [tests/test_combine_regressions.py](../../tests/test_combine_regressions.py)
- [tests/test_responsible_scheduling.py](../../tests/test_responsible_scheduling.py)

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md) · [Модули](README.md)
