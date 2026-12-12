"""Посты с трансляциями в Telegram и MAX, редакторы и зеркало каналов."""
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import max_post
import mirror
from access import can_publish, esc, is_superadmin, show_teams_screen
from app import bot
from config import MAX_API_URL, MAX_BOT_TOKEN, MAX_CA_FILE
from handlers.people import from_forward

log = logging.getLogger("media_bot")
router = Router()

MAXPOST_INTRO = (
    "<b>Пост с трансляциями</b>\n\n"
    "Пришли картинку (можно с подписью) и до трёх ссылок — YouTube, RuTube "
    "и VK Видео. Порядок любой, ссылки узнаю сам.\n\n"
    "Опубликую в Telegram-канал и MAX-канал. Подпись к картинке станет текстом "
    "поста. Когда всё готово — жми «Опубликовать»."
)


class MaxPost(StatesGroup):
    collecting = State()


class EditorForm(StatesGroup):
    waiting = State()


EDITOR_HELP = (
    "<b>Редактор каналов</b>\n\n"
    "Перешли мне сообщение человека — возьму его telegram id. Или пришли id числом.\n\n"
    "Редактор сможет публиковать посты с трансляциями в Telegram и MAX, "
    "но не настраивать каналы."
)


max_publishing = set()


@router.channel_post()
async def on_channel_post(message: Message):
    """Пост, опубликованный прямо в Telegram-канале, уходит в MAX."""
    try:
        await mirror.on_tg_post(bot, message)
    except Exception:
        log.exception("не удалось переслать пост Telegram в MAX")


def empty_draft() -> dict:
    return {
        "links": {}, "text": "", "photo": "", "file": "", "file_name": "",
        "file_type": "", "sent_max": False, "sent_tg": False,
    }


def max_channel() -> str:
    return mirror.max_channel()


def tg_post_channel() -> str:
    return mirror.tg_channel()


def tg_post_title() -> str:
    return db.get_app_setting("tg_post_chat_title") or tg_post_channel() or "Telegram-канал"


def max_ready() -> bool:
    return bool(MAX_BOT_TOKEN and max_channel())


def tg_ready() -> bool:
    return bool(tg_post_channel())


def max_apply(draft: dict, text: str):
    links, rest, unknown = max_post.split_message(text or "")
    draft["links"].update(links)
    if rest:
        draft["text"] = rest  # последняя подпись/текст важнее прежнего
    return links, rest, unknown


def max_unknown_note(unknown: list) -> str:
    if not unknown:
        return ""
    shown = ", ".join(esc(url) for url in unknown[:3])
    if len(shown) > 300:
        shown = shown[:300] + "…"
    more = f" и ещё {len(unknown) - 3}" if len(unknown) > 3 else ""
    return f"Не понял: {shown}{more}\nНужны ссылки YouTube, RuTube или VK Видео."


def channel_state(draft: dict, key: str, ready: bool) -> str:
    if draft.get(key):
        return "✅ опубликовано"
    return "—" if ready else "не настроен"


def max_status(draft: dict) -> str:
    lines = ["<b>Черновик поста</b>", ""]
    lines.append("Картинка: " + ("✅" if draft.get("photo") or draft.get("file") else "—"))
    text = draft.get("text") or ""
    lines.append("Текст: " + (esc(text[:300]) + ("…" if len(text) > 300 else "") if text else "—"))
    lines.append("Ссылки:")
    links = draft.get("links") or {}
    for key, title in max_post.PROVIDERS:
        lines.append(("✅ " if key in links else "— ") + esc(title))
    lines.append("")
    lines.append("Telegram: " + channel_state(draft, "sent_tg", tg_ready()))
    lines.append("MAX: " + channel_state(draft, "sent_max", max_ready()))
    if not links:
        lines.append("\nПришли хотя бы одну ссылку.")
    return "\n".join(lines)


async def max_preview(message: Message, draft: dict, note: str = ""):
    text = max_status(draft)
    if note:
        text += "\n\n" + note
    markup = kb.maxpost_draft(bool(draft.get("links")))
    if draft.get("photo"):
        await message.answer_photo(draft["photo"], caption=text[:1024], reply_markup=markup)
    else:
        await message.answer(text[:4000], reply_markup=markup)


def telegram_markup(links: dict):
    rows = [
        [InlineKeyboardButton(text=text, url=url) for text, url in row]
        for row in max_post.link_rows(links)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def publish_telegram(chat_id, draft: dict):
    """Тот же пост в Telegram-канал: картинка и кнопки-ссылки."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        pass
    links = draft["links"]
    markup = telegram_markup(links)
    text = draft.get("text") or ""
    try:
        if draft.get("photo"):
            return await bot.send_photo(
                chat_id, draft["photo"], caption=text[:1024] or None,
                reply_markup=markup, parse_mode=None)
        if draft.get("file"):
            return await bot.send_document(
                chat_id, draft["file"], caption=text[:1024] or None,
                reply_markup=markup, parse_mode=None)
        return await bot.send_message(
            chat_id, text[:4096] or "Трансляция",
            reply_markup=markup, parse_mode=None)
    except TelegramBadRequest:
        # картинку/файл не приняли — публикуем текстом со ссылками
        tail = "\n".join(
            f"{title}: {url}" for row in max_post.link_rows(links) for title, url in row
        )
        full = f"{text[:3000]}\n\n{tail}".strip() or "Трансляция"
        return await bot.send_message(
            chat_id, full[:4096], reply_markup=markup, parse_mode=None)


def editors_text() -> str:
    rows = db.all_editors()
    if not rows:
        return (
            "<b>Редакторы</b>\n\nПока никого.\n"
            "Редактор сможет публиковать посты с трансляциями в Telegram и MAX, "
            "но не настраивать каналы."
        )
    lines = [
        "<b>Редакторы</b>", "",
        "Могут публиковать посты, но не настраивать каналы.", "",
    ]
    for e in rows:
        nick = f" @{e['username']}" if e["username"] else ""
        lines.append(f"• {esc(e['name'] or 'id')}{esc(nick)} (<code>{e['tg_id']}</code>)")
    return "\n".join(lines)


@router.message(Command("maxpost"))
async def cmd_maxpost(message: Message, state: FSMContext):
    if message.chat.type != "private" or not can_publish(message.from_user.id):
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())


@router.callback_query(F.data == "maxpost")
async def cb_maxpost(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer()


@router.message(MaxPost.collecting, F.photo)
async def on_maxpost_photo(message: Message, state: FSMContext):
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    draft["photo"] = message.photo[-1].file_id
    draft["file"] = ""
    _, _, unknown = max_apply(draft, message.caption or "")
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@router.message(MaxPost.collecting, F.document)
async def on_maxpost_file(message: Message, state: FSMContext):
    doc = message.document
    if not (doc.mime_type or "").startswith("image/"):
        await message.answer("Это не картинка. Пришли изображение или фото.")
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    draft.update(
        photo="", file=doc.file_id,
        file_name=doc.file_name or "image.jpg",
        file_type=doc.mime_type,
    )
    _, _, unknown = max_apply(draft, message.caption or "")
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@router.callback_query(F.data == "mx:reset")
async def cb_maxpost_reset(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer("Очистил")


@router.callback_query(F.data == "mx:cancel")
async def cb_maxpost_cancel(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await show_teams_screen(cb.message, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "mx:go")
async def cb_maxpost_publish(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    uid = cb.from_user.id
    if uid in max_publishing:
        await cb.answer("Уже публикую…")
        return
    max_publishing.add(uid)
    try:
        draft = (await state.get_data()).get("maxpost") or {}
        if not draft.get("links"):
            await cb.answer("Сначала пришли ссылку", show_alert=True)
            return
        if not max_ready() and not tg_ready():
            await cb.answer("Каналы не настроены", show_alert=True)
            if is_superadmin(cb.from_user.id):
                await cb.message.answer(
                    "Не опубликовать: ни Telegram-канал, ни MAX-канал не настроены.\n"
                    "Telegram: добавь бота админом в канал — id сохраню сам.\n"
                    "MAX: /maxchannel."
                )
            else:
                await cb.message.answer(
                    "Каналы ещё не настроены — попроси суперадмина настроить "
                    "Telegram-канал и MAX."
                )
            return
        await cb.answer("Публикую…")
        results = []

        if max_ready() and not draft.get("sent_max"):
            image = None
            filename, content_type = "image.jpg", "image/jpeg"
            try:
                if draft.get("photo"):
                    buf = await bot.download(draft["photo"])
                    image = buf.read() if buf else None
                elif draft.get("file"):
                    buf = await bot.download(draft["file"])
                    image = buf.read() if buf else None
                    filename = draft.get("file_name") or "image.jpg"
                    content_type = draft.get("file_type") or "image/jpeg"
                payload, mode = await max_post.publish(
                    MAX_BOT_TOKEN, MAX_API_URL, max_channel(), draft.get("text") or "",
                    draft["links"], image, filename, content_type, MAX_CA_FILE,
                )
                # Это ручная публикация, а не зеркало: обратно её не пересылаем.
                mirror.ignore("max", max_post.message_id(payload))
                draft["sent_max"] = True
                results.append(f"MAX ✅ ({mode})")
            except Exception as e:
                log.exception("MAX: пост не опубликован")
                results.append(f"MAX ❌ {e}")
        elif draft.get("sent_max"):
            results.append("MAX ✅ уже")
        else:
            results.append("MAX — не настроен")

        if tg_ready() and not draft.get("sent_tg"):
            try:
                sent = await publish_telegram(tg_post_channel(), draft)
                mirror.ignore("tg", getattr(sent, "message_id", ""))
                draft["sent_tg"] = True
                results.append("Telegram ✅")
            except Exception as e:
                log.exception("Telegram: пост не опубликован")
                results.append(f"Telegram ❌ {e}")
        elif draft.get("sent_tg"):
            results.append("Telegram ✅ уже")
        else:
            results.append("Telegram — не настроен")

        await state.update_data(maxpost=draft)
        if draft.get("sent_max") and draft.get("sent_tg"):
            await state.clear()
            await cb.message.answer("Опубликовано:\n" + "\n".join(results))
            await show_teams_screen(cb.message, cb.from_user.id)
        else:
            await cb.message.answer(
                "Опубликовано не везде:\n" + "\n".join(results)
                + "\n\nИсправь и нажми «Опубликовать» ещё раз — уже отправленное "
                "повторно не уйдёт."
            )
    finally:
        max_publishing.discard(uid)


@router.message(Command("postchannel"))
async def cmd_postchannel(message: Message, command: CommandObject = None):
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip() if command else ""
    if arg.lstrip("-").isdigit():
        # У канала в Telegram id начинается с -100; голое число — его хвост.
        chat_id = arg if arg.startswith("-") else f"-100{arg}"
        db.set_app_setting("tg_post_chat_id", chat_id)
        db.set_app_setting("tg_post_chat_title", chat_id)
        await message.answer(f"Запомнил Telegram-канал <code>{esc(chat_id)}</code>.")
        return
    current = tg_post_channel()
    if current:
        await message.answer(
            f"Посты идут в Telegram-канал «{esc(tg_post_title())}» "
            f"(<code>{esc(current)}</code>).\n"
            "Чтобы сменить: добавь бота админом в новый канал — id сохраню сам, "
            "или пришли <code>/postchannel -100…</code>."
        )
    else:
        await message.answer(
            "Добавь меня администратором в Telegram-канал — id сохраню сам. "
            "Либо пришли <code>/postchannel -100…</code>."
        )


@router.callback_query(F.data == "editors")
async def cb_editors(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await cb.message.edit_text(editors_text(), reply_markup=kb.editors_menu(db.all_editors()))
    await cb.answer()


@router.callback_query(F.data == "ed:add")
async def cb_editor_add(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await state.set_state(EditorForm.waiting)
    await cb.message.edit_text(EDITOR_HELP, reply_markup=kb.cancel_to("editors"))
    await cb.answer()


@router.callback_query(F.data.startswith("ed:del:"))
async def cb_editor_del(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    try:
        tg_id = int(cb.data.rsplit(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    db.remove_editor(tg_id)
    await cb.message.edit_text(editors_text(), reply_markup=kb.editors_menu(db.all_editors()))
    await cb.answer("Снял доступ")


@router.message(Command("maxchannel"))
async def cmd_maxchannel(message: Message, command: CommandObject = None):
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip() if command else ""
    if arg.lstrip("-").isdigit():
        db.set_app_setting("max_channel_id", arg)
        await message.answer(f"Запомнил канал MAX: <code>{esc(arg)}</code>.")
        return
    if not MAX_BOT_TOKEN:
        await message.answer("Не задан MAX_BOT_TOKEN в .env.")
        return
    if mirror.webhook_mode():
        await message.answer(
            "В режиме вебхука авто-поиск канала недоступен: long polling занят. "
            "Пришли chat_id вручную: <code>/maxchannel -100…</code>."
        )
        return
    await message.answer(
        "Жду событие от MAX. Удали MAX-бота из канала и добавь снова — "
        "у меня есть 60 секунд, чтобы поймать chat_id."
    )
    try:
        chat_id = await max_post.find_channel(MAX_BOT_TOKEN, MAX_API_URL, 60, MAX_CA_FILE)
    except Exception as e:
        await message.answer(
            f"MAX не ответил: {esc(e)}\n"
            "Можно прислать chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    if not chat_id:
        await message.answer(
            "Не поймал событие. Проверь, что MAX-бот добавлен в канал, и повтори "
            "или пришли chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    db.set_app_setting("max_channel_id", chat_id)
    await message.answer(f"Готово: публикую в канал <code>{esc(chat_id)}</code>.")


@router.message(Command("mirror"))
async def cmd_mirror(message: Message, command: CommandObject = None):
    """Автоматическое зеркало Telegram-канал <-> MAX-канал."""
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower() if command else ""
    if arg in ("on", "вкл", "1"):
        db.set_app_setting("mirror_enabled", "1")
        # Следующий опрос MAX начнётся с текущего места, без старой очереди.
        db.set_app_setting("max_update_marker", "")
        db.set_app_setting("max_mirror_since", "")
        await message.answer(
            "Зеркало включено: новый пост в одном канале уйдёт в другой."
        )
        return
    if arg in ("off", "выкл", "0"):
        db.set_app_setting("mirror_enabled", "0")
        db.set_app_setting("max_update_marker", "")
        await message.answer("Зеркало выключено.")
        return
    await message.answer(
        mirror.status_text()
        + "\n\nПост, опубликованный в одном канале, автоматически уходит в другой.\n"
        "<code>/mirror on</code> или <code>/mirror off</code> — переключить."
    )


@router.message(EditorForm.waiting)
async def on_editor_input(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        await state.clear()
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        await state.clear()
        await show_teams_screen(message, message.from_user.id)
        return
    tg_id, username, name = from_forward(message)
    if tg_id is None and username is None and text:
        if text.isdigit():
            tg_id = int(text)
        elif text.startswith("@"):
            username = text[1:]
    if tg_id is None and username:
        person = db.find_person_by_username(username)
        if person and person["tg_id"]:
            tg_id = person["tg_id"]
            name = name or person["name"]
    if tg_id is None:
        await message.answer(
            "Не понял. Перешли сообщение человека или пришли его tg id числом."
        )
        return
    if not name or not username:
        try:
            chat = await bot.get_chat(tg_id)
            name = name or chat.first_name or chat.title
            username = username or chat.username
        except Exception:
            pass
    db.add_editor(tg_id, name, username)
    await state.clear()
    note = ""
    try:
        await bot.send_message(
            tg_id,
            "Тебя назначили редактором каналов. Открой /menu → «📢 Пост в каналы»: "
            "пришли картинку и ссылки на трансляции, я опубликую их в Telegram и MAX.",
        )
    except Exception as e:
        note = "\n⚠️ Написать ему не смог — пусть нажмёт «Старт» у бота."
        log.warning("не отправил уведомление редактору %s: %s", tg_id, e)
    await message.answer(
        f"Добавил редактора: <b>{esc(name or tg_id)}</b>{note}\n\n{editors_text()}",
        reply_markup=kb.editors_menu(db.all_editors()),
    )


@router.message(MaxPost.collecting)
async def on_maxpost_text(message: Message, state: FSMContext):
    text = message.text or ""
    if text.startswith("/"):
        # неизвестная команда: выходим из редактора, не записывая её в текст поста
        await state.clear()
        await show_teams_screen(message, message.from_user.id)
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    links, rest, unknown = max_apply(draft, text)
    if not links and not rest and not unknown:
        await message.answer("Пришли картинку, текст или ссылку на трансляцию.")
        return
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))
