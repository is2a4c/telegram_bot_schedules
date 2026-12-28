# `handlers/maxpost.py` — посты в каналы, редакторы и зеркало

Ручная публикация постов о трансляциях сразу в Telegram-канал и MAX-канал, управление
редакторами и команды настройки каналов и зеркала.

## Сценарий публикации (FSM `MaxPost.collecting`)

1. Вход через команду `/maxpost` (`cmd_maxpost`) или кнопку «📢 Пост в каналы» (`maxpost`,
   `cb_maxpost`). Доступ — `can_publish` (суперадмины и глобальные редакторы).
2. Сбор черновика (`draft`): пользователь присылает картинку (сообщением с подписью или
   файлом — `on_maxpost_photo` / `on_maxpost_file`) и до трёх ссылок YouTube / RuTube /
   VK Видео в любом порядке (`on_maxpost_text` → `max_apply` через `max_post.detect_provider`).
   Подпись к картинке становится текстом поста.
3. Предпросмотр (`max_preview`, `max_status`, `channel_state`) показывает готовность каждой
   площадки и распознанные/нераспознанные ссылки (`max_unknown_note`).
4. `mx:go` (`cb_maxpost_publish`) отправляет пост в обе площадки: Telegram с inline-кнопками
   ссылок (`telegram_markup`, `publish_telegram`) и MAX через `max_post.publish`.
   **Частичный успех не теряется**: куда пост уже ушёл — запоминается, при повторной
   публикации досылается только оставшаяся площадка.
5. `mx:reset` — сброс черновика, `mx:cancel` — отмена и выход из FSM. Защита от параллельной
   двойной отправки — множество `max_publishing`.

## Команды суперадмина

- `/postchannel -100…` (`cmd_postchannel`) — задать Telegram-канал для постов и зеркала
  (бот должен быть администратором канала). Без аргумента показывает текущий канал.
- `/maxchannel [-100…]` (`cmd_maxchannel`) — задать MAX-канал. Без аргумента ловит `chat_id`
  при удалении и повторном добавлении бота в канал в течение минуты (событие `bot_added`).
- `/mirror on|off` без аргумента (`cmd_mirror`) — включить/выключить зеркало каналов или
  показать `mirror.status_text()`. По умолчанию зеркало активно, если заданы оба канала.
- Кнопки редакторов: `editors` (`cb_editors`), `ed:add` (`cb_editor_add` + FSM
  `EditorForm.waiting` → `on_editor_input`, принимает пересланное сообщение, id или @ник),
  `ed:del:<tg_id>` (`cb_editor_del`). Редакторы хранятся в таблице `editors` и не получают
  прав на команды.
- `on_channel_post` (`@router.channel_post()`) — пост, выложенный прямо в привязанный
  Telegram-канал, зеркалируется в MAX через `mirror.on_tg_post` (если зеркало включено).

## Инварианты

- `MAX_CHANNEL_ID` — канал только для постов редакторов и зеркала: расписания служений
  сюда не публикуются (расписание выходит в чат команды `teams.group_chat_id`).

## Проверки

- [tests/test_maxpost_handlers.py](../../tests/test_maxpost_handlers.py), [tests/test_max_extra.py](../../tests/test_max_extra.py)
- [tests/test_editors.py](../../tests/test_editors.py), [tests/test_sec_max.py](../../tests/test_sec_max.py)

---

[← На главную](../../README.md#модули-проекта) · [Роутеры](handlers.md) · [Модули](README.md)
