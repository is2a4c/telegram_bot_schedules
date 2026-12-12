"""Права доступа, HTML-экранирование и проверка команды из FSM или callback."""
import html
from datetime import date as date_cls
from typing import Optional, Union

from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext

import config
import db
import keyboards as kb

TEAMS_INTRO = (
    "<b>Медиа-расписание</b>\n\n"
    "Выбери команду — внутри карточки всё разбито по разделам: «📅 Служения», "
    "«👥 Команда», «🤖 Автопилот» и «⚙️ Настройки»."
)


def esc(text) -> str:
    """Экранировать имя/ник: у людей в Telegram встречаются < > &."""
    return html.escape(str(text or ""), quote=False)


def is_superadmin(user_id: int) -> bool:
    # Никакого «ADMINS пуст — значит, админы все»: это наследие одиночного
    # режима, в мультикомандном оно делало любого куратора суперадмином и
    # открывало ему чужие команды. Без ADMINS суперадминов просто нет.
    return user_id in config.ADMINS


def can_publish(user_id: int) -> bool:
    """Посты в каналы: суперадмин или назначенный редактор."""
    return is_superadmin(user_id) or db.is_editor(user_id)


def can_manage(team_id: int, user_id: int) -> bool:
    if is_superadmin(user_id):
        return True
    team = db.get_team(team_id)
    return bool(team and team["curator_tg_id"] == user_id)


def role_scope(team_id: int, user_id: int) -> Optional[set]:
    """Чем в команде может управлять пользователь: None — всей командой
    (суперадмин/куратор команды), иначе — ключи ролей, которые он курирует
    (пустое множество — ничем)."""
    if can_manage(team_id, user_id):
        return None
    return db.curated_roles(team_id, user_id)


def can_view(team_id: int, user_id: int) -> bool:
    """Открыть команду: целиком или хотя бы как куратор одной из её ролей."""
    return role_scope(team_id, user_id) != set()


def can_manage_role(team_id: int, role_key: str, user_id: int) -> bool:
    scope = role_scope(team_id, user_id)
    return scope is None or role_key in scope


def can_edit_checklist(team_id: int, role: Optional[str], user_id: int) -> bool:
    """Создавать/менять чек-лист: куратор команды — любой, куратор роли — свой."""
    if role is None:
        return can_manage(team_id, user_id)
    return can_manage_role(team_id, role, user_id)


def can_see_checklist(team_id: int, role: Optional[str], user_id: int) -> bool:
    scope = role_scope(team_id, user_id)
    if scope is None:
        return True
    return bool(role and role in scope)


def can_mark_checklist(
    team_id: int, role: Optional[str], schedule_id: Optional[int], user_id: int
) -> bool:
    """Отмечать пункты: куратор (команды/роли) и тот, кто стоит на роли в этот день."""
    if can_edit_checklist(team_id, role, user_id):
        return True
    if schedule_id is None:
        return False
    return any(
        a["tg_id"] == user_id
        and a["status"] in ("pending", "confirmed")
        and (role is None or a["role"] == role)
        for a in db.assignments_of(schedule_id)
    )


def can_mark_on_date(
    team_id: int, role: Optional[str], schedule_id: Optional[int],
    user_id: int, iso: Optional[str],
) -> bool:
    """Отметки на прошлую дату — только у куратора: история не переписывается."""
    if not can_mark_checklist(team_id, role, schedule_id, user_id):
        return False
    if iso and iso < date_cls.today().isoformat():
        return can_edit_checklist(team_id, role, user_id)
    return True


def has_console_access(user_id: int) -> bool:
    if is_superadmin(user_id) or db.is_editor(user_id):
        return True
    if db.teams_with_curated_roles(user_id):
        return True
    return any(t["curator_tg_id"] == user_id for t in db.all_teams())


def accessible_teams(user_id: int) -> list:
    """Команды, которые этот пользователь может открыть (целиком или как куратор роли)."""
    if is_superadmin(user_id):
        return db.all_teams()
    by_role = db.teams_with_curated_roles(user_id)
    return [t for t in db.all_teams() if t["curator_tg_id"] == user_id or t["id"] in by_role]


async def show_teams_screen(event: Union[CallbackQuery, Message], user_id: int):
    """Список команд — точка входа. Дальше всё (расписание/люди/автопилот)
    открывается только через карточку конкретной команды, никакого
    неявного «текущего» выбора."""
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
        await event.message.edit_text(text, reply_markup=markup)
    else:
        await event.answer(text, reply_markup=markup)


async def require_team(
    event: Union[CallbackQuery, Message], state: FSMContext, role_curator_ok: bool = False
) -> Optional[int]:
    """Команда должна быть выбрана заранее — тапом по ней в списке команд
    (это записывается в FSM-контекст при открытии карточки команды, см. cb_team).
    Если контекст потерян или доступ к этой команде пропал — просто
    возвращаем к списку команд.

    role_curator_ok — экран доступен и куратору роли (он видит команду, но
    менять может только своё — это проверяет уже сам обработчик)."""
    data = await state.get_data()
    team_id = data.get("team_id")
    uid = event.from_user.id
    allowed = can_view if role_curator_ok else can_manage
    if team_id is not None and allowed(team_id, uid):
        return team_id
    await show_teams_screen(event, uid)
    if isinstance(event, CallbackQuery):
        await event.answer()
    return None


async def require_team_id(
    cb: CallbackQuery, state: FSMContext, team_id: int, role_curator_ok: bool = False
) -> Optional[int]:
    """Проверить доступ к team_id из кнопки и сбросить чужую открытую форму в FSM."""
    allowed = can_view if role_curator_ok else can_manage
    if db.get_team(team_id) and allowed(team_id, cb.from_user.id):
        if (await state.get_data()).get("team_id") != team_id:
            await state.set_state(None)
            await state.update_data(team_id=team_id)
        return team_id
    await cb.answer("Эта команда тебе больше недоступна", show_alert=True)
    return None


async def require_schedule_team(
    cb: CallbackQuery, state: FSMContext, role_curator_ok: bool = False
) -> tuple:
    """(team_id, дата) из кнопки «xx:<дата>[:<team_id>]».

    Кнопки уведомлений несут team_id сами: к нажатию в FSM может быть выбрана
    другая команда (или никакой — после перезапуска), и без него дата
    открылась бы или опубликовалась у чужой команды."""
    parts = cb.data.split(":")
    iso = parts[1]
    if len(parts) < 3:
        return await require_team(cb, state, role_curator_ok), iso
    team_id = await require_team_id(cb, state, int(parts[2]), role_curator_ok)
    return team_id, iso
