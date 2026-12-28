# Справочник модулей

Каталог коротких страниц по каждому модулю кода. Главная страница проекта —
[README.md](../../README.md), общая архитектура и инварианты —
[docs/architecture.md](../architecture.md).

## Ядро и точка входа

| Модуль | Назначение |
|---|---|
| [bot.py](bot.md) | точка входа, фоновый цикл и heartbeat |
| [app.py](app.md) | единственные `Bot` и `Dispatcher`, общие Telegram-объекты |
| [config.py](config.md) | переменные окружения и значения по умолчанию |
| [access.py](access.md) | права, `require_team`, HTML-экранирование |

## Данные и алгоритмы

| Модуль | Назначение |
|---|---|
| [db.py](db.md) | единственный слой SQL, схема и миграции SQLite |
| [scheduler.py](scheduler.md) | min-cost max-flow сборка, приоритет из истории, текст поста и листа |
| [assignments.py](assignments.md) | вопросы, ответы, замены, кнопки поста, итоги и публикация |
| [auto.py](auto.md) | всегда включённый автопилот и месячные отчёты |

## Доставка и клавиатуры

| Модуль | Назначение |
|---|---|
| [notifications.py](notifications.md) | `local_now()` и дневное окно отправок |
| [notifier.py](notifier.md) | отправка сообщений кураторам и участникам, ретраи |
| [keyboards.py](keyboards.md) | inline- и reply-клавиатуры без бизнес-логики |

## MAX и интеграции

| Модуль | Назначение |
|---|---|
| [max_post.py](max_post.md) | клиент MAX Bot API и публикация постов о трансляциях |
| [mirror.py](mirror.md) | двустороннее зеркало каналов, вебхук и polling MAX |

## Обработчики Telegram

| Модуль | Назначение |
|---|---|
| [handlers/](handlers.md) | `setup_routers` и порядок подключения роутеров |
| [handlers/common.py](handlers-common.md) | `/start`, `/help`, меню, обучение, группы, ошибки |
| [handlers/teams.py](handlers-teams.md) | команды, роли, кураторы, дни и время начала |
| [handlers/people.py](handlers-people.md) | ростер, навыки, активность, добавление людей |
| [handlers/schedules.py](handlers-schedules.md) | карточка расписания, слоты, лист, брони, публикация |
| [handlers/autopilot.py](handlers-autopilot.md) | настройки автопилота, `lead_days` и чат команды |
| [handlers/maxpost.py](handlers-maxpost.md) | посты в TG/MAX, редакторы, каналы и зеркало |

## Утилиты и запуск

| Модуль | Назначение |
|---|---|
| [seed.py](seed.md) | разовое наполнение ростера из JSON |
| [import_history.py](import_history.md) | импорт прошлых расписаний из JSON |
| [docker_entrypoint.py](docker_entrypoint.md) | подготовка тома `/data` и сброс привилегий в Docker |

Эксплуатация, systemd, Docker, бэкапы и сеть описаны в [deploy/README.md](../../deploy/README.md).

---

[← На главную](../../README.md#модули-проекта) · [Архитектура](../architecture.md)
