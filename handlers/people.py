"""Ростер команды, навыки, добавление, переименование и удаление людей."""
import logging
import re
from typing import Optional

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import scheduler
from access import (
    can_manage, can_manage_role, can_view, esc, is_superadmin, require_team, role_scope, safe_edit,
)
from assignments import sync_published_schedule
from notifications import local_now, today_iso
from app import bot

log = logging.getLogger("media_bot")
router = Router()

ADD_HELP = (
    "<b>Добавить человека</b>\n\n"
    "Самый надёжный способ — <b>перешли мне любое его сообщение</b>: "
    "я сразу возьму имя и смогу ему писать.\n\n"
    "Иначе пришли одно из:\n"
    "• <code>@ник</code> — привяжу, когда он нажмёт «Старт»\n"
    "• его telegram id числом\n"
    "• просто имя — если его нет в Telegram; "
    "тогда про него я буду спрашивать тебя\n"
)


WHO_HELP = (
    "Перешли мне любое его сообщение — самый надёжный способ, id возьму сразу.\n"
    "Либо пришли <code>@ник</code> — сработает, если он уже нажимал «Старт» у бота "
    "(иначе я не узнаю его id)."
)


ROSTER_TEXT = (
    "<b>Кто в команде</b>\nВыбери человека, чтобы назначить роли.\n"
    "<i>🌱 — стажёр · ⏳ N — не участвовал N последних событий (выше в приоритете)</i>"
)


@router.callback_query(F.data == "list")
async def cb_list(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    if not db.all_people(team_id):
        rows = []
        if can_manage(team_id, cb.from_user.id):
            rows.append([kb.btn("➕ Добавить человека", "add")])
        rows.append([kb.back(f"tm:{team_id}")])
        hint = "добавляются кнопкой ниже." if can_manage(team_id, cb.from_user.id) else "добавляются куратором команды."
        await safe_edit(
            cb,
            f"Список пуст. Люди подтягиваются из привязанной группы команды или {hint}",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()
        return
    await safe_edit(cb, ROSTER_TEXT, roster_kb(team_id, cb.from_user.id))
    await cb.answer()


def roster_kb(team_id: int, user_id: int) -> InlineKeyboardMarkup:
    manage = can_manage(team_id, user_id)
    return kb.roster(
        team_id, full=manage, is_superadmin=is_superadmin(user_id), can_add=manage
    )


def person_kb(person_id: int, team_id: int, user_id: int) -> InlineKeyboardMarkup:
    return kb.person(
        person_id, team_id, role_scope(team_id, user_id),
        can_manage_team=can_manage(team_id, user_id), is_superadmin=is_superadmin(user_id),
    )


def person_text(person_id: int) -> str:
    p = db.get_person(person_id)
    status = "\n🚫 Выключен из расписания." if not p["active"] else ""
    gap = db.service_gaps(p["team_id"], local_now().date().isoformat()).get(person_id, 0)
    rest = f"⏳ Не участвовал: <b>{gap}</b> {scheduler.services_word(gap)} подряд\n" if gap else ""
    return (
        f"<b>{esc(kb.label(p))}</b>\n<code>{p['tg_id'] or 'нет tg id'}</code>{status}\n"
        f"{rest}Роль: — → ответственный → стажёр → —."
    )


@router.callback_query(F.data.startswith("pp:"))
async def cb_person(cb: CallbackQuery, state: FSMContext):
    try:
        pid = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    p = db.get_person(pid)
    if not p or not can_view(p["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await state.update_data(team_id=p["team_id"])
    await cb.answer()
    await safe_edit(cb, person_text(pid), person_kb(pid, p["team_id"], cb.from_user.id))


@router.callback_query(F.data.startswith("sk:"))
async def cb_skill(cb: CallbackQuery):
    try:
        _, pid_raw, role_key = cb.data.split(":")
        pid = int(pid_raw)
    except (ValueError, IndexError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    p = db.get_person(pid)
    if not p or not can_manage_role(p["team_id"], role_key, cb.from_user.id):
        await cb.answer("Это не твоя роль", show_alert=True)
        return
    role = db.role_by_key(p["team_id"], role_key)
    if not role:
        await cb.answer("Этой роли больше нет", show_alert=True)
        return
    st = kb.skill_state(pid, role_key)
    try:
        if st is None:
            db.set_skill(pid, role_key, "responsible")
            note = "ответственный"
        elif st == "responsible":
            db.set_skill(pid, role_key, "trainee")
            note = "стажёр"
        else:
            db.drop_skill(pid, role_key)
            note = "убрал"
    except ValueError as e:
        await cb.answer(str(e), show_alert=True)
        return
    await cb.answer(f"{role.title}: {note}")
    try:
        await cb.message.edit_reply_markup(reply_markup=person_kb(pid, p["team_id"], cb.from_user.id))
    except Exception as e:
        log.warning("не смог обновить клавиатуру навыков %s: %s", pid, e)


@router.callback_query(F.data.startswith("tg:"))
async def cb_toggle_active(cb: CallbackQuery):
    try:
        pid = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    person = db.get_person(pid)
    if not person or not can_manage(person["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    db.set_active(pid, not person["active"])
    await cb.answer("Вернул в расписание" if not person["active"] else "Убрал из расписания")
    await safe_edit(cb, person_text(pid), person_kb(pid, person["team_id"], cb.from_user.id))


@router.callback_query(F.data.startswith("pc:"))
async def cb_person_curator(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    try:
        action = parts[1]
        team_id, person_id = int(parts[2]), int(parts[3])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    person = db.get_person(person_id)
    if not person or person["team_id"] != team_id or not db.get_team(team_id):
        await cb.answer("Человек не найден", show_alert=True)
        return
    tg_id = person["tg_id"]
    if action == "t":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if not tg_id:
            await cb.answer("У человека пока нет Telegram id", show_alert=True)
            return
        team = db.get_team(team_id)
        removing = team["curator_tg_id"] == tg_id
        db.set_team_curator(team_id, None if removing else tg_id)
        await state.update_data(team_id=team_id)
        await cb.answer("Куратор команды снят" if removing else "Куратор команды назначен")
        await safe_edit(cb, person_text(person_id), person_kb(person_id, team_id, cb.from_user.id))
        return

    if not can_manage(team_id, cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    if not tg_id:
        await cb.answer("У человека пока нет Telegram id", show_alert=True)
        return

    if action == "r":
        curated = db.curated_roles(team_id, tg_id)
        await cb.answer()
        await safe_edit(
            cb,
            f"<b>Кураторские роли · {esc(kb.label(person))}</b>\nВыбери роли под управлением человека.",
            kb.person_role_curators(team_id, person_id, curated),
        )
        return

    if action == "rt" and len(parts) > 4:
        role_key = parts[4]
        role = db.role_by_key(team_id, role_key)
        if not role:
            await cb.answer("Роли уже нет", show_alert=True)
            return
        curated = db.curated_roles(team_id, tg_id)
        if role_key in curated:
            db.remove_role_curator(team_id, role_key, tg_id)
            note = f"Снял кураторство: {role.title}"
        else:
            db.add_role_curator(team_id, role_key, tg_id)
            note = f"Куратор роли: {role.title}"
        await state.update_data(team_id=team_id)
        await cb.answer(note)
        await safe_edit(
            cb,
            f"<b>Кураторские роли · {esc(kb.label(person))}</b>\nВыбери роли под управлением человека.",
            kb.person_role_curators(team_id, person_id, db.curated_roles(team_id, tg_id)),
        )
        return

    await cb.answer("Некорректная кнопка", show_alert=True)


@router.callback_query(F.data == "sync")
async def cb_sync(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    if team_id is not None and can_view(team_id, cb.from_user.id):
        await cb.answer("Имена обновляются автоматически при активности людей")
        await safe_edit(cb, ROSTER_TEXT, roster_kb(team_id, cb.from_user.id))
    else:
        await cb.answer("Имена обновляются автоматически при активности людей")


class AddPerson(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "add")
async def cb_add(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=False)
    if team_id is None:
        return
    await state.set_state(AddPerson.waiting)
    await state.update_data(team_id=team_id)
    await cb.message.edit_text(ADD_HELP, reply_markup=kb.cancel_add())
    await cb.answer()


@router.callback_query(F.data == "add:cancel")
async def cb_add_cancel(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    await state.clear()
    if team_id is not None and can_view(team_id, cb.from_user.id):
        await state.update_data(team_id=team_id)
    else:
        team_id = await require_team(cb, state, role_curator_ok=True)
        if team_id is None:
            return
    await safe_edit(cb, ROSTER_TEXT, roster_kb(team_id, cb.from_user.id))
    await cb.answer("Отменил")


def from_forward(message: Message):
    """Достать человека из пересланного сообщения."""
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None, None, None
    user = getattr(origin, "sender_user", None)
    if user:                                   # обычная пересылка
        return user.id, user.username, user.first_name
    hidden = getattr(origin, "sender_user_name", None)
    if hidden:                                 # человек скрыл ссылку на профиль
        return None, None, hidden
    return None, None, None


@router.message(AddPerson.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_add_input(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    if team_id is None or not can_manage(team_id, message.from_user.id):
        await state.clear()
        await message.answer("Добавлять людей может только куратор команды.")
        return
    tg_id, username, name = from_forward(message)

    if tg_id is None and username is None and name is None:
        text = (message.text or "").strip()
        if not text:
            await message.answer("Не понял. Перешли сообщение или пришли @ник, id или имя.")
            return
        if text.isdigit():
            tg_id = int(text)
        elif text.startswith("@"):
            username = text[1:].strip()
            if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", username):
                await message.answer(
                    "Ник должен содержать только латинские буквы, цифры и _ (например @username)."
                )
                return
        else:
            name = text

    # не заводим второго такого же
    if tg_id:
        existing = db.get_person_by_tg_id(tg_id)
        if existing:
            await state.clear()
            await state.update_data(team_id=team_id)
            if existing["team_id"] == team_id:
                await message.answer(
                    f"{esc(existing['name'])} уже в команде.",
                    reply_markup=person_kb(existing["id"], team_id, message.from_user.id),
                )
            else:
                await message.answer("Этот telegram-аккаунт уже состоит в другой команде.")
            return
    if username:
        for p in db.all_people(team_id):
            if (p["username"] or "").lower() == username.lower():
                await state.clear()
                await state.update_data(team_id=team_id)
                await message.answer(
                    f"{esc(p['name'])} уже в команде.",
                    reply_markup=person_kb(p["id"], team_id, message.from_user.id),
                )
                return

    if tg_id:
        pid = db.add_person_by_tg_id(team_id, tg_id)
        if not name or not username:
            try:
                chat = await bot.get_chat(tg_id)
                name = name or chat.first_name or chat.title
                username = username or chat.username
            except Exception:
                pass
        db.update_identity(pid, name, username)
    else:
        try:
            pid = db.add_person(team_id, (name or f"@{username}")[:80], username, [])
        except ValueError as e:
            await state.clear()
            await state.update_data(team_id=team_id)
            await message.answer(str(e))
            return

    await state.clear()
    await state.update_data(team_id=team_id)
    p = db.get_person(pid)
    hint = ""
    if not p["tg_id"]:
        hint = (
            "\n\n⚠️ Telegram id пока нет — писать ему я не смогу, "
            "пока он не нажмёт «Старт» у бота."
        )
    await message.answer(
        f"Добавил: <b>{esc(p['name'])}</b>{hint}\n\nТеперь отметь роли.",
        reply_markup=person_kb(pid, team_id, message.from_user.id),
    )


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_person(cb: CallbackQuery):
    parts = cb.data.split(":")
    try:
        pid = int(parts[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    p = db.get_person(pid)
    if not p or not can_manage(p["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    if len(parts) > 2 and parts[2] == "yes":
        db.delete_person(pid)
        await cb.answer(f"{p['name']} удалён")
        await safe_edit(cb, ROSTER_TEXT, roster_kb(p["team_id"], cb.from_user.id))
        try:
            for s in db.schedules_from(p["team_id"], today_iso()):
                if s["status"] == "published" and not scheduler.service_started(p["team_id"], s["date"]):
                    await sync_published_schedule(s["id"])
        except Exception as e:
            log.warning("не смог синхронизировать посты после удаления человека %s: %s", pid, e)
        return
    await cb.answer()
    await cb.message.edit_text(
        f"Удалить <b>{esc(p['name'])}</b> из команды?\n\n"
        "Он исчезнет из будущих расписаний вместе со своими назначениями.\n"
        "<i>Если это временно — лучше «🚫 Выключить», тогда история сохранится.</i>",
        reply_markup=kb.delete_confirm(pid),
    )


class RenamePerson(StatesGroup):
    waiting = State()


@router.callback_query(F.data.startswith("rn:"))
async def cb_rename_start(cb: CallbackQuery, state: FSMContext):
    try:
        pid = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    p = db.get_person(pid)
    if not p or not can_manage(p["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(RenamePerson.waiting)
    await state.update_data(person_id=pid)
    await cb.message.edit_text(
        f"Как теперь зовут {esc(p['name'])}? Пришли новое имя текстом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.btn("Отмена", f"pp:{pid}")]]),
    )
    await cb.answer()


@router.message(RenamePerson.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_rename_input(message: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("person_id")
    p = db.get_person(pid) if pid else None
    if not p or not can_manage(p["team_id"], message.from_user.id):
        await state.clear()
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("Пусто. Пришли имя текстом.")
        return
    db.rename(pid, name[:80])
    await state.clear()
    await state.update_data(team_id=p["team_id"])
    await message.answer(
        f"Теперь это <b>{esc(name)}</b>.", reply_markup=person_kb(pid, p["team_id"], message.from_user.id)
    )


async def resolve_tg_id(message: Message, team_id: int) -> Optional[int]:
    """tg id из пересланного сообщения, числа или @ника (ник — только если
    человек из этой команды уже жал «Старт»). None — не вышло, причину уже
    написали в ответ."""
    tg_id, username, _name = from_forward(message)
    if tg_id is None and username is None:
        text = (message.text or "").strip()
        if text.startswith("@"):
            username = text[1:]
        elif text.isdigit():
            tg_id = int(text)
        else:
            await message.answer("Не понял. Перешли сообщение или пришли @ник/id.")
            return None
    if tg_id is None and username:
        person = next(
            (p for p in db.all_people(team_id) if (p["username"] or "").lower() == username.lower()),
            None,
        )
        tg_id = person["tg_id"] if person else None
        if tg_id is None:
            await message.answer(
                f"Пока не знаю id @{esc(username)} — он должен хотя бы раз нажать «Старт» у "
                "бота. Попроси его сделать это и пришли ник ещё раз."
            )
    return tg_id
