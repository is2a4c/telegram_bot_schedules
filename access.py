"""Права доступа, HTML-экранирование и проверка команды из FSM или callback."""
import html
import logging
from typing import Optional, Union

from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError

import config
import db
import keyboards as kb
from app import bot

log = logging.getLogger("media_bot")

TEAMS_INTRO = (
    "<b>Медиа-расписание</b>\n\n"
    "Выбери команду. Внутри — расписание ближайшего служения, люди и настройки."
)


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def is_superadmin(user_id: int) -> bool:
    return user_id in config.ADMINS


def can_publish(user_id: int) -> bool:
    return is_superadmin(user_id) or db.is_editor(user_id)


def can_manage(team_id: int, user_id: int) -> bool:
    if is_superadmin(user_id):
        return True
    team = db.get_team(team_id)
    return bool(team and team["curator_tg_id"] == user_id)


def role_scope(team_id: int, user_id: int) -> Optional[set]:
    if can_manage(team_id, user_id):
        return None
    return db.curated_roles(team_id, user_id)


def can_view(team_id: int, user_id: int) -> bool:
    return role_scope(team_id, user_id) != set()


def can_manage_role(team_id: int, role_key: str, user_id: int) -> bool:
    scope = role_scope(team_id, user_id)
    return scope is None or role_key in scope


def has_console_access(user_id: int) -> bool:
    if is_superadmin(user_id) or db.is_editor(user_id):
        return True
    if db.teams_with_curated_roles(user_id):
        return True
    return any(t["curator_tg_id"] == user_id for t in db.all_teams())


def accessible_teams(user_id: int) -> list:
    if is_superadmin(user_id):
        return db.all_teams()
    by_role = db.teams_with_curated_roles(user_id)
    return [t for t in db.all_teams() if t["curator_tg_id"] == user_id or t["id"] in by_role]


async def safe_edit(cb: CallbackQuery, text: str, reply_markup=None) -> bool:
    """Безопасно перерисовать экран под кнопкой: без падений на удалённых/старых сообщениях."""
    msg = getattr(cb, "message", None)
    if msg is None or not hasattr(msg, "edit_text"):
        try:
            await bot.send_message(cb.from_user.id, text, reply_markup=reply_markup)
            return True
        except Exception as e:
            log.warning("не смог отправить экран %s: %s", cb.from_user.id, e)
            return False
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
        return True
    except TelegramBadRequest as e:
        low = str(e).lower()
        if "not modified" in low:
            return True
        if any(part in low for part in ("not found", "can't be edited", "message to edit")):
            try:
                await bot.send_message(cb.from_user.id, text, reply_markup=reply_markup)
                return True
            except Exception as send_err:
                log.warning("не смог отправить новый экран %s: %s", cb.from_user.id, send_err)
                return False
        log.warning("не смог отредактировать экран: %s", e)
        return False
    except (TelegramNetworkError, TelegramServerError) as e:
        log.warning("сбой сети при отрисовке экрана: %s", e)
        return False


async def show_teams_screen(event: Union[CallbackQuery, Message], user_id: int):
    teams = accessible_teams(user_id)
    su = is_superadmin(user_id)
    publish = can_publish(user_id)
    if not teams and su:
        text = "<b>Команд пока нет</b>\nСоздай первую, чтобы начать."
    elif not teams and publish:
        text = (
            "<b>Редактор каналов</b>\n\n"
            "Можешь публиковать посты с трансляциями в Telegram и MAX. "
            "Нажми «📢 Пост в каналы»."
        )
    else:
        text = TEAMS_INTRO
    markup = kb.teams_menu(teams, su, publish)
    if isinstance(event, CallbackQuery):
        await safe_edit(event, text, markup)
    else:
        await event.answer(text, reply_markup=markup)


async def _reset_to_team(state: FSMContext, team_id: int):
    await state.clear()
    await state.update_data(team_id=team_id)


async def require_team(
    event: Union[CallbackQuery, Message], state: FSMContext, role_curator_ok: bool = False
) -> Optional[int]:
    data = await state.get_data()
    team_id = data.get("team_id")
    uid = event.from_user.id
    allowed = can_view if role_curator_ok else can_manage
    if team_id is not None and allowed(team_id, uid):
        if isinstance(event, CallbackQuery):
            await _reset_to_team(state, team_id)
        return team_id
    await show_teams_screen(event, uid)
    if isinstance(event, CallbackQuery):
        await event.answer()
    return None


async def require_team_id(
    cb: CallbackQuery, state: FSMContext, team_id: int, role_curator_ok: bool = False
) -> Optional[int]:
    allowed = can_view if role_curator_ok else can_manage
    if db.get_team(team_id) and allowed(team_id, cb.from_user.id):
        await _reset_to_team(state, team_id)
        return team_id
    await cb.answer("Эта команда тебе больше недоступна", show_alert=True)
    return None


async def require_schedule_team(
    cb: CallbackQuery, state: FSMContext, role_curator_ok: bool = False
) -> tuple:
    parts = cb.data.split(":")
    if len(parts) < 2:
        await cb.answer("Некорректные данные кнопки", show_alert=True)
        return None, ""
    iso = parts[1]
    try:
        from datetime import date as date_cls
        date_cls.fromisoformat(iso)
    except ValueError:
        await cb.answer("Некорректная дата", show_alert=True)
        return None, iso
    if len(parts) < 3:
        return await require_team(cb, state, role_curator_ok), iso
    try:
        team_id_raw = int(parts[2])
    except ValueError:
        await cb.answer("Некорректный id команды", show_alert=True)
        return None, iso
    team_id = await require_team_id(cb, state, team_id_raw, role_curator_ok)
    return team_id, iso
