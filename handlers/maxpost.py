"""Посты с трансляциями в Telegram и MAX, редакторы и зеркало каналов."""
import logging
from typing import Optional

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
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
    if not mirror.enabled() or not mirror._is_tg_channel(message.chat):
        raise SkipHandler()
    try:
        await mirror.on_tg_post(bot, message)
    except Exception:
        log.exception("не удалось переслать пост Telegram в MAX")


def empty_draft() -> dict:
    return {
        "links": {}, "text": "", "photo": "", "file": "", "file_name": "",
        "file_type": "", "sent_max": False, "sent_tg": False,
        "sent_max_mid": "", "sent_max_chat": "",
        "sent_tg_message_id": None, "sent_tg_chat": "",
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


def _clip_escaped(value: str, max_len: int) -> str:
    """Обрезать экранированную строку без разрезания HTML-сущности."""
    if len(value) <= max_len:
        return value
    cut = value[:max(0, max_len - 1)]
    if cut.rfind("&") > cut.rfind(";"):
        cut = cut[:cut.rfind("&")]
    return cut + "…"


def max_unknown_note(unknown: list, max_len: int = 300) -> str:
    if not unknown:
        return ""
    raw = ", ".join(str(url) for url in unknown[:3])
    more = f" и ещё {len(unknown) - 3}" if len(unknown) > 3 else ""
    raw_budget = max(20, min(len(raw), max_len // 2))
    shown_raw = raw[:raw_budget] + ("…" if len(raw) > raw_budget else "")
    shown = _clip_escaped(esc(shown_raw), max_len)
    return f"Не понял: {shown}{more}\nНужны ссылки YouTube, RuTube или VK Видео."


def channel_state(draft: dict, key: str, ready: bool) -> str:
    if draft.get(key):
        return "✅ опубликовано"
    return "—" if ready else "не настроен"


def max_status(draft: dict, limit: int = 4096) -> str:
    text = draft.get("text") or ""
    links = draft.get("links") or {}
    budget = min(300, max(20, limit - 420))
    result = ""
    while True:
        shown = esc(text[:budget]) + ("…" if len(text) > budget else "") if text else "—"
        lines = [
            "<b>Черновик поста</b>", "",
            "Картинка: " + ("✅" if draft.get("photo") or draft.get("file") else "—"),
            "Текст: " + shown,
            "Ссылки:",
        ]
        for key, title in max_post.PROVIDERS:
            lines.append(("✅ " if key in links else "— ") + esc(title))
        lines.append("")
        lines.append("Telegram: " + channel_state(draft, "sent_tg", tg_ready()))
        lines.append("MAX: " + channel_state(draft, "sent_max", max_ready()))
        if not links:
            lines.append("\nПришли хотя бы одну ссылку.")
        result = "\n".join(lines)
        if len(result) <= limit or budget <= 20:
            return result
        budget = max(20, budget * 2 // 3)


async def max_preview(message: Message, draft: dict, note: str = ""):
    limit = 1024 if draft.get("photo") else 4096
    if note and len(note) > limit - 340:
        note = _clip_escaped(note, limit - 340)
    note_tail = "\n\n" + note if note else ""
    budget = limit - len(note_tail) - 4
    text = max_status(draft, limit=max(250, budget))
    full = text + note_tail
    if len(full) > limit:
        full = max_status(draft, limit=limit)
    markup = kb.maxpost_draft(bool(draft.get("links")))
    if draft.get("photo"):
        await message.answer_photo(draft["photo"], caption=full, reply_markup=markup)
    else:
        await message.answer(full[:4096], reply_markup=markup)


def telegram_markup(links: dict):
    rows = [
        [InlineKeyboardButton(text=text, url=url) for text, url in row]
        for row in max_post.link_rows(links)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _as_chat_id(chat_id):
    try:
        return int(chat_id)
    except (TypeError, ValueError):
        return chat_id


async def publish_telegram(chat_id, draft: dict):
    """Тот же пост в Telegram-канал: картинка и кнопки-ссылки."""
    chat_id = _as_chat_id(chat_id)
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


def _is_not_found_error(error: Exception) -> bool:
    msg = str(error).lower()
    return any(token in msg for token in (
        "not found", "message_not_found", "message to edit not found", "404",
        "не найден", "deleted",
    ))


async def _clear_keep_team(state: FSMContext) -> None:
    data = await state.get_data()
    team_id = data.get("team_id")
    await state.clear()
    if team_id is not None:
        await state.update_data(team_id=team_id)


async def _draft_image(draft: dict):
    image = None
    filename, content_type = "image.jpg", "image/jpeg"
    if draft.get("photo"):
        buf = await bot.download(draft["photo"])
        image = buf.read() if buf else None
    elif draft.get("file"):
        buf = await bot.download(draft["file"])
        image = buf.read() if buf else None
        filename = draft.get("file_name") or "image.jpg"
        content_type = draft.get("file_type") or "image/jpeg"
    return image, filename, content_type


async def _send_or_edit_max(draft: dict) -> tuple[bool, str]:
    links = draft.get("links") or {}
    text = draft.get("text") or "Трансляция"
    mid = str(draft.get("sent_max_mid") or "")
    resent = False
    if mid:
        client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
        buttons = max_post.keyboard(links)["payload"]["buttons"] if links else []
        try:
            image, filename, content_type = await _draft_image(draft)
            if image:
                token = await client.upload_image(image, filename, content_type)
                attachments = [{"type": "image", "payload": {"token": token}}]
                if buttons:
                    attachments.append({"type": "inline_keyboard", "payload": {"buttons": buttons}})
                await client.edit_message(mid, text, attachments=attachments)
            else:
                await client.edit_message(mid, text, buttons=buttons)
            return True, "MAX ✅ (пост обновлён)"
        except Exception as error:
            if "not modified" in str(error).lower():
                return True, "MAX ✅ (без изменений)"
            if not _is_not_found_error(error):
                log.exception("MAX: не удалось отредактировать пост %s", mid)
                return False, f"MAX ❌ {error}"
            log.warning("MAX: старый пост %s недоступен для правки, публикую заново: %s", mid, error)
            resent = True

    image, filename, content_type = await _draft_image(draft)
    payload, mode = await max_post.publish(
        MAX_BOT_TOKEN, MAX_API_URL, max_channel(), draft.get("text") or "",
        links, image, filename, content_type, MAX_CA_FILE,
    )
    sent_mid = max_post.message_id(payload)
    if not sent_mid and isinstance(payload, dict):
        sent_mid = str(payload.get("message_id") or "")
    # Сначала фиксируем успех публикации, потом необязательная отметка в зеркале.
    draft["sent_max"] = True
    draft["sent_max_mid"] = sent_mid
    draft["sent_max_chat"] = str(max_channel())
    try:
        if sent_mid:
            mirror.ignore("max", sent_mid)
    except Exception as error:
        log.warning("MAX: пост отправлен, но не удалось записать mirror_map: %s", error)
    suffix = " — обновил пост заново" if resent else ""
    return True, f"MAX ✅ ({mode}){suffix}"


async def _send_or_edit_tg(draft: dict) -> tuple[bool, str]:
    chat = _as_chat_id(draft.get("sent_tg_chat") or tg_post_channel())
    msg_id = draft.get("sent_tg_message_id")
    resent = False
    if msg_id:
        markup = telegram_markup(draft.get("links") or {})
        text = draft.get("text") or ""
        try:
            if draft.get("photo") or draft.get("file"):
                await bot.edit_message_caption(
                    chat_id=chat, message_id=int(msg_id),
                    caption=text[:1024] or None, reply_markup=markup, parse_mode=None,
                )
            else:
                await bot.edit_message_text(
                    text=text[:4096] or "Трансляция", chat_id=chat, message_id=int(msg_id),
                    reply_markup=markup, parse_mode=None,
                )
            return True, "Telegram ✅ (пост обновлён)"
        except Exception as error:
            if "not modified" in str(error).lower():
                return True, "Telegram ✅ (без изменений)"
            if not _is_not_found_error(error):
                log.exception("Telegram: не удалось отредактировать пост %s", msg_id)
                return False, f"Telegram ❌ {error}"
            log.warning("Telegram: пост %s недоступен для правки, публикую заново: %s", msg_id, error)
            resent = True

    tg_chat = tg_post_channel()
    sent = await publish_telegram(tg_chat, draft)
    sent_id = getattr(sent, "message_id", None)
    draft["sent_tg"] = True
    draft["sent_tg_message_id"] = sent_id
    draft["sent_tg_chat"] = str(tg_chat)
    try:
        if sent_id is not None:
            mirror.ignore("tg", mirror.tg_post_key(tg_chat, sent_id))
    except Exception as error:
        log.warning("TG: пост отправлен, но не удалось записать mirror_map: %s", error)
    suffix = " (обновил пост заново)" if resent else ""
    return True, f"Telegram ✅{suffix}"


async def _check_collecting(message: Message, state: FSMContext) -> bool:
    if message.chat.type != "private":
        return False
    if not can_publish(message.from_user.id):
        await _clear_keep_team(state)
        await message.answer("У тебя больше нет прав публиковать посты в каналы. Черновик очищен.")
        return False
    return True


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
        await _clear_keep_team(state)
        await cb.answer("Нет прав публиковать посты", show_alert=True)
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer()


@router.message(F.chat.type == "private", MaxPost.collecting, F.photo)
async def on_maxpost_photo(message: Message, state: FSMContext):
    if not await _check_collecting(message, state):
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    draft["photo"] = message.photo[-1].file_id
    draft["file"] = ""
    _, _, unknown = max_apply(draft, message.caption or "")
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@router.message(F.chat.type == "private", MaxPost.collecting, F.document)
async def on_maxpost_file(message: Message, state: FSMContext):
    if not await _check_collecting(message, state):
        return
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
        await _clear_keep_team(state)
        await cb.answer("Нет прав публиковать посты", show_alert=True)
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer("Очистил")


@router.callback_query(F.data == "mx:cancel")
async def cb_maxpost_cancel(cb: CallbackQuery, state: FSMContext):
    await _clear_keep_team(state)
    await show_teams_screen(cb.message, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "mx:go")
async def cb_maxpost_publish(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await _clear_keep_team(state)
        await cb.answer("Нет прав публиковать посты", show_alert=True)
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
        run_ok = True
        try:
            if max_ready():
                ok_max, line = await _send_or_edit_max(draft)
                results.append(line)
                run_ok = run_ok and ok_max
            if tg_ready():
                ok_tg, line = await _send_or_edit_tg(draft)
                results.append(line)
                run_ok = run_ok and ok_tg
        except Exception as e:
            log.exception("Не удалось завершить публикацию черновика")
            run_ok = False
            results.append(f"Ошибка публикации: {e}")

        draft.setdefault("sent_max", False)
        draft.setdefault("sent_tg", False)
        complete = (run_ok
                    and (draft.get("sent_max") or not max_ready())
                    and (draft.get("sent_tg") or not tg_ready()))
        if complete:
            await _clear_keep_team(state)
            await cb.message.answer("Готово, опубликовал:\n" + "\n".join(results))
            await show_teams_screen(cb.message, cb.from_user.id)
        else:
            await state.update_data(maxpost=draft)
            await cb.message.answer(
                "Опубликовано не везде:\n" + "\n".join(results)
                + "\n\nИсправь и нажми «Опубликовать» ещё раз — уже отправленное "
                "обновится на месте или уйдёт повторно."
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
    await _clear_keep_team(state)
    await cb.message.edit_text(editors_text(), reply_markup=kb.editors_menu(db.all_editors()))
    await cb.answer()


@router.callback_query(F.data == "ed:add")
async def cb_editor_add(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    await _clear_keep_team(state)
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
    if mirror.webhook_running() or (not mirror._poll_running and mirror.webhook_mode()):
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
        found: Optional[dict] = await mirror.find_max_channel(timeout=60)
    except Exception as e:
        await message.answer(
            f"MAX не ответил: {esc(e)}\n"
            "Можно прислать chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    chat_id = found.get("chat_id") if isinstance(found, dict) else found
    if not chat_id:
        await message.answer(
            "Не поймал событие. Проверь, что MAX-бот добавлен в канал, и повтори "
            "или пришли chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    db.set_app_setting("max_channel_id", str(chat_id))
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
        db.set_app_setting("max_poll_marker", "")
        db.set_app_setting("max_mirror_since", "")
        await message.answer(
            "Зеркало включено: новый пост в одном канале уйдёт в другой."
        )
        return
    if arg in ("off", "выкл", "0"):
        db.set_app_setting("mirror_enabled", "0")
        db.set_app_setting("max_update_marker", "")
        db.set_app_setting("max_poll_marker", "")
        await message.answer("Зеркало выключено.")
        return
    await message.answer(
        mirror.status_text()
        + "\n\nПост, опубликованный в одном канале, автоматически уходит в другой.\n"
        "<code>/mirror on</code> или <code>/mirror off</code> — переключить."
    )


@router.message(F.chat.type == "private", EditorForm.waiting)
async def on_editor_input(message: Message, state: FSMContext):
    if message.chat.type != "private":
        return
    if not is_superadmin(message.from_user.id):
        await _clear_keep_team(state)
        await message.answer("Нет прав суперадмина — добавление редактора отменено.")
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        await _clear_keep_team(state)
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
        except Exception as e:
            log.warning("не удалось получить данные чата %s: %s", tg_id, e)
    db.add_editor(tg_id, name, username)
    await _clear_keep_team(state)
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


@router.message(F.chat.type == "private", MaxPost.collecting)
async def on_maxpost_text(message: Message, state: FSMContext):
    if not await _check_collecting(message, state):
        return
    text = message.text or ""
    if text.startswith("/"):
        # неизвестная команда: выходим из редактора, не записывая её в текст поста
        await _clear_keep_team(state)
        await show_teams_screen(message, message.from_user.id)
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    links, rest, unknown = max_apply(draft, text)
    if not links and not rest and not unknown:
        await message.answer("Пришли картинку, текст или ссылку на трансляцию.")
        return
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))
