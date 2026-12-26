"""Ростер команды, навыки, добавление, переименование и удаление людей."""
import logging
from typing import Optional

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import scheduler
from access import (
    can_manage, can_manage_role, can_view, esc, require_team, role_scope, safe_edit,
)
from assignments import sync_published_schedule
from notifications import today_iso
from app import bot
from notifications import local_now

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
        await safe_edit(
            cb,
            "Список пуст. Люди подтягиваются сами из привязанной группы (см. «🔗 Группа» в настройках), "
            "или добавь человека кнопкой ниже.",
            InlineKeyboardMarkup(inline_keyboard=[
                [kb.btn("➕ Добавить человека", "add")],
                [kb.back(f"tm:{team_id}")],
            ]),
        )
        await cb.answer()
        return
    await safe_edit(cb, ROSTER_TEXT, roster_kb(team_id, cb.from_user.id))
    await cb.answer()


def roster_kb(team_id: int, user_id: int) -> InlineKeyboardMarkup:
    return kb.roster(team_id, full=can_manage(team_id, user_id))


def person_kb(person_id: int, team_id: int, user_id: int) -> InlineKeyboardMarkup:
    """Карточка человека: куратору роли — только переключатели его ролей."""
    return kb.person(person_id, team_id, role_scope(team_id, user_id))


def person_text(person_id: int) -> str:
    p = db.get_person(person_id)
    status = "" if p["active"] else "\n🚫 Временно не ставим в расписание."
    gap = db.service_gaps(p["team_id"], local_now().date().isoformat()).get(person_id, 0)
    rest = (
        f"⏳ Не участвовал: <b>{gap}</b> {scheduler.services_word(gap)} подряд"
        if gap else "⏳ В очереди после тех, кто не участвовал дольше."
    )
    return (
        f"<b>{esc(kb.label(p))}</b>\n<code>{p['tg_id'] or 'нет tg id'}</code>{status}\n\n"
        f"{rest}\n\n"
        "Жми на роль, чтобы переключить: <b>—</b> → <b>ответственный</b> → "
        "<b>стажёр</b> → <b>—</b>.\n"
        "<i>Стажёр учится у ответственного и повышается, когда не хватает ответственных. "
        "Одновременно человек может обучаться только в одной роли.</i>"
    )


@router.callback_query(F.data.startswith("pp:"))
async def cb_person(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
    p = db.get_person(pid)
    if not p or not can_view(p["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    # цель отмены RenamePerson — сбросить, иначе зависшее ожидание текста
    # перехватит следующее не связанное с формой сообщение
    await state.set_state(None)
    await safe_edit(cb, person_text(pid), person_kb(pid, p["team_id"], cb.from_user.id))
    await cb.answer()


@router.callback_query(F.data.startswith("sk:"))
async def cb_skill(cb: CallbackQuery):
    _, pid, role_key = cb.data.split(":")
    pid = int(pid)
    p = db.get_person(pid)
    if not p or not can_manage_role(p["team_id"], role_key, cb.from_user.id):
        await cb.answer("Это не твоя роль", show_alert=True)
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
    await cb.message.edit_reply_markup(reply_markup=person_kb(pid, p["team_id"], cb.from_user.id))
    role = db.role_by_key(p["team_id"], role_key)
    await cb.answer(f"{role.title if role else role_key}: {note}")


@router.callback_query(F.data.startswith("tg:"))
async def cb_toggle_active(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    person = db.get_person(pid)
    if not person or not can_manage(person["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    db.set_active(pid, not person["active"])
    await cb.message.edit_text(person_text(pid), reply_markup=kb.person(pid, person["team_id"]))
    await cb.answer("Вернул в расписание" if not person["active"] else "Убрал из расписания")


@router.callback_query(F.data == "sync")
async def cb_sync(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.answer("Спрашиваю Telegram…")
    updated = 0
    for p in db.all_people(team_id):
        if not p["tg_id"]:
            continue
        try:
            chat = await bot.get_chat(p["tg_id"])
        except Exception:
            continue
        db.update_identity(p["id"], chat.first_name or chat.title, chat.username)
        updated += 1
    await cb.message.edit_text(
        f"{ROSTER_TEXT}\n\nОбновил: {updated} чел. Остальные подтянутся, "
        "когда нажмут «Старт».",
        reply_markup=kb.roster(team_id),
    )


class AddPerson(StatesGroup):
    waiting = State()


@router.callback_query(F.data == "add")
async def cb_add(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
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
    if team_id is None or not can_view(team_id, message.from_user.id):
        await state.clear()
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
            username = text[1:]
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
    pid = int(parts[1])
    p = db.get_person(pid)
    if not p or not can_manage(p["team_id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    if len(parts) > 2 and parts[2] == "yes":
        db.delete_person(pid)
        await cb.message.edit_text(ROSTER_TEXT, reply_markup=kb.roster(p["team_id"]))
        await cb.answer(f"{p['name']} удалён")
        for s in db.schedules_from(p["team_id"], today_iso()):
            if s["status"] == "published":
                await sync_published_schedule(s["id"])
        return
    await cb.message.edit_text(
        f"Удалить <b>{esc(p['name'])}</b> из команды?\n\n"
        "Он исчезнет из будущих расписаний вместе со своими назначениями.\n"
        "<i>Если это временно — лучше «🚫 Выключить», тогда история сохранится.</i>",
        reply_markup=kb.delete_confirm(pid),
    )
    await cb.answer()


class RenamePerson(StatesGroup):
    waiting = State()


@router.callback_query(F.data.startswith("rn:"))
async def cb_rename_start(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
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
        f"Теперь это <b>{esc(name)}</b>.", reply_markup=kb.person(pid, p["team_id"])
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
                f"Пока не знаю id @{username} — он должен хотя бы раз нажать «Старт» у "
                "бота. Попроси его сделать это и пришли ник ещё раз."
            )
    return tg_id
