"""Создание и настройка команд, ролей, кураторов и времени начала служения."""
import logging
import re
from typing import Optional

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import scheduler
from access import can_manage, can_view, esc, is_superadmin, role_scope, safe_edit, show_teams_screen
from assignments import sync_published_schedule
from handlers.autopilot import auto_text
from handlers.schedules import show_nearest_card
from notifications import today_iso
from app import bot
from handlers.common import (
    PENDING_GROUP_LINK, clear_pending_for_user, ensure_bot_username, group_link_url, note_pending,
)
from handlers.people import ROSTER_TEXT, WHO_HELP, resolve_tg_id, roster_kb
from notifications import local_now

log = logging.getLogger("media_bot")
router = Router()


def parse_clock(text: str) -> Optional[str]:
    """«9:30», «09.30», «930» -> «09:30»."""
    raw = (text or "").strip()
    match = re.fullmatch(r"(\d{1,2})[:.](\d{2})", raw)
    if not match and re.fullmatch(r"\d{3,4}", raw):
        raw = raw[:-2] + ":" + raw[-2:]
        match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if hours > 23 or minutes > 59:
        return None
    return f"{hours:02d}:{minutes:02d}"

CURATOR_HELP = "<b>Назначить куратора</b>\n\n" + WHO_HELP

ROLE_HELP = (
    "Пришли одной строкой: <b>эмодзи название количество</b>\n"
    "Например: <code>📹 Оператор 2</code>\n"
    "Количество слотов можно не указывать — возьму 1."
)


class TeamForm(StatesGroup):
    waiting_name = State()


class RoleForm(StatesGroup):
    waiting = State()


class CuratorForm(StatesGroup):
    waiting = State()


class RoleCuratorForm(StatesGroup):
    waiting = State()


class ServiceTimeForm(StatesGroup):
    waiting = State()


def curator_name(tg_id: int) -> str:
    p = db.get_person_by_tg_id(tg_id)
    return kb.label(p) if p else f"id {tg_id}"


def role_curators_view(team_id: int, role) -> tuple:
    """Экран кураторов одной роли: текст и кнопки."""
    ids = db.role_curators(team_id, role.key)
    who = "\n".join(f"• {esc(curator_name(t))}" for t in ids) or "пока никого"
    text = (
        f"<b>Кураторы роли {role.emoji} {esc(role.title)}</b>\n{who}\n\n"
        "Куратор роли видит расписания и людей команды, но менять может только "
        "эту роль: ставить и заменять людей в её слотах, отмечать, кто её умеет. "
        "Уведомления по этой роли тоже приходят ему. Тап по куратору — снять."
    )
    return text, kb.role_curators_of(team_id, role.key, [(t, curator_name(t)) for t in ids])


def team_text(team) -> str:
    group = (
        esc(team["group_chat_title"] or team["group_chat_id"])
        if team["group_chat_id"] else "не привязана"
    )
    curator = f"<code>{team['curator_tg_id']}</code>" if team["curator_tg_id"] else "не назначен"
    day = db.main_service_day(team["id"])
    start = db.service_start_times(team["id"]).get(day) or "не задано"
    return (
        f"<b>{esc(team['name'])}</b>\n\n"
        f"Событие: {kb.WEEKDAYS_FULL[day]} в {start}\n"
        f"Группа: {group} · Куратор: {curator}\n"
        "Автопилот всегда включён."
    )


def priority_text(team_id: int) -> str:
    """Активные люди по убыванию серии пропусков опубликованных служений."""
    gaps = db.service_gaps(team_id, local_now().date().isoformat())
    roles = {r.key: r.title for r in db.roles_for_team(team_id) if not r.combine}
    skills = db.skills_by_person(team_id)
    people = sorted(
        (p for p in db.all_people(team_id) if p["active"]),
        key=lambda p: (-gaps.get(p["id"], 0), p["name"].lower()),
    )
    lines = ["<b>📊 Приоритет людей</b>", ""]
    for p in people:
        gap = gaps.get(p["id"], 0)
        role_names = ", ".join(
            roles[role] for role, _ in sorted(skills.get(p["id"], ())) if role in roles
        )
        status = f"не участвовал {gap} {scheduler.services_word(gap)}" if gap else "в очереди после отдохнувших"
        suffix = f" · {esc(role_names)}" if role_names else ""
        lines.append(f"• {esc(kb.label(p))}{suffix} — ⏳ <b>{gap}</b> ({status})")
    lines += [
        "",
        "Считаются опубликованные расписания после последнего подтверждённого участия. "
        "Чем больше число, тем раньше человек получит место в основной роли.",
    ]
    return "\n".join(lines)


def service_time_view(team_id: int) -> tuple:
    times = db.service_start_times(team_id)
    days = db.service_days(team_id)
    lines = [
        "<b>Начало события по дням</b>",
        "Нажми на день, чтобы задать время.",
        "",
    ]
    for weekday in range(7):
        value = times.get(weekday, "—")
        marker = " •" if weekday in days else ""
        lines.append(f"{kb.WEEKDAYS[weekday]}: {value}{marker}")
    lines += [
        "",
        "• — дни событий из автопилота. От этого времени автопилот считает публикацию.",
    ]
    return "\n".join(lines), kb.service_time_menu(team_id, times, days)


@router.callback_query(F.data == "team_add")
async def cb_team_add(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(TeamForm.waiting_name)
    await cb.message.edit_text(
        "<b>Новая команда</b>\n\nКак назвать? Например «Команда площадки» или «Медиа-команда».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.btn("Отмена", "menu")]]),
    )
    await cb.answer()


@router.message(TeamForm.waiting_name, lambda m: not (m.text or "").startswith("/"))
@router.message(TeamForm.waiting_name, lambda m: not (m.text or "").startswith("/"))
async def on_team_name(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        await state.clear()
        return
    name = (message.text or "").strip()[:60]
    if not name:
        await message.answer("Пусто. Пришли название текстом.")
        return
    team_id = db.create_team(name)
    await state.clear()
    await state.update_data(team_id=team_id)
    await message.answer(
        f"Команда «{esc(name)}» создана. Сначала добавь роли, которые нужны вашему расписанию "
        "(например: «📹 Оператор 2», «🎧 Звук 1»). Для дополнительных задач включи роли тип «🤝 Совмещаемая».\n\n"
        "Потом привяжи группу кнопкой «🔗 Группа» в настройках — люди подтянутся сами.",
        reply_markup=kb.roles_menu(team_id),
    )




@router.callback_query(F.data.startswith("tm:"))
async def cb_team(cb: CallbackQuery, state: FSMContext):
    # эти экраны — обычные цели кнопки «Отмена» из форм ролей/куратора (см.
    # role_form_cancel/curator_form_cancel): без сброса состояния зависшее
    # ожидание текста продолжало бы перехватывать следующее сообщение
    # пользователя, даже никак не связанное с формой
    parts = cb.data.split(":")
    try:
        team_id = int(parts[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    action = parts[2] if len(parts) > 2 else None
    if action != "group":
        clear_pending_for_user(cb.from_user.id)
    # Любой переход по экранам настроек сбрасывает висящую форму ввода;
    # ветки, открывающие форму, выставляют своё state ниже по коду.
    await state.clear()
    await state.update_data(team_id=team_id)
    arg = parts[3] if len(parts) > 3 else None
    # "yes" сидит в разных местах в зависимости от формы callback_data:
    # у role_del есть свой аргумент (key) перед подтверждением — "...:role_del:{key}:yes",
    # а у del аргумента нет вообще — "...:del:yes", и "yes" — это сам arg. Не завязываемся
    # на одно только "arg == yes" сразу для обоих случаев — иначе роль, случайно
    # получившая ключ "yes" (например, название «Yes»), удалилась бы без подтверждения.
    confirmed = (
        (action == "del" and arg == "yes")
        or (action == "role_del" and len(parts) > 4 and parts[4] == "yes")
    )

    if action is None:
        uid = cb.from_user.id
        if not can_view(team_id, uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        team = db.get_team(team_id)
        if not team:
            await cb.answer("Команда уже удалена", show_alert=True)
            await show_teams_screen(cb, uid)
            return
        await state.clear()
        await state.update_data(team_id=team_id)
        text = team_text(team)
        scope = role_scope(team_id, uid)
        if scope is not None:
            mine = [r for r in db.roles_for_team(team_id) if r.key in scope]
            text += "\n\nТы куратор роли: " + ", ".join(
                f"{r.emoji} {esc(r.title)}" for r in mine
            )
        await cb.message.edit_text(
            text, reply_markup=kb.team_card(team_id, full=scope is None)
        )
        await cb.answer()
        return

    if action == "cat":
        uid = cb.from_user.id
        await state.clear()
        await state.update_data(team_id=team_id)
        if not can_view(team_id, uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        full = role_scope(team_id, uid) is None
        if arg == "work":
            await show_nearest_card(cb, team_id)
            await cb.answer()
            return
        if arg == "team":
            text, markup = ROSTER_TEXT, roster_kb(team_id, uid)
        elif arg == "auto" and full:
            text, markup = auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(uid))
        elif arg == "settings" and full:
            text, markup = auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(uid))
        else:
            await cb.answer("Раздел недоступен", show_alert=True)
            return
        await safe_edit(cb, text, markup)
        await cb.answer()
        return

    if action == "team_admin":
        if not can_manage(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await state.clear()
        await state.update_data(team_id=team_id)
        await safe_edit(
            cb,
            "<b>👥 Роли и кураторы</b>\n\nЗдесь управление ролями и правами кураторов. "
            "Обычные навыки людей правятся в «👥 Команда» по человеку.",
            kb.team_people_menu(team_id, is_superadmin(cb.from_user.id), full=True),
        )
        await cb.answer()
        return

    if action in ("priority", "points"):
        if not can_view(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await cb.message.edit_text(
            priority_text(team_id),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back(f"tm:{team_id}")]]),
        )
        await cb.answer()
        return

    if action in ("rcur", "rcur_role", "rcur_add", "rcur_del"):
        if not can_manage(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if action == "rcur":
            await cb.message.edit_text(
                "<b>Кураторы ролей</b>\nВыбери роль, чтобы назначить или снять её кураторов.",
                reply_markup=kb.role_curators_menu(team_id),
            )
            await cb.answer()
            return
        role = db.role_by_key(team_id, arg)
        if not role:
            await cb.answer("Роли уже нет", show_alert=True)
            await cb.message.edit_text(
                "<b>Кураторы ролей</b>", reply_markup=kb.role_curators_menu(team_id)
            )
            return
        if action == "rcur_add":
            await state.set_state(RoleCuratorForm.waiting)
            await state.update_data(team_id=team_id, role_key=role.key)
            await cb.message.edit_text(
                f"<b>Куратор роли {role.emoji} {esc(role.title)}</b>\n\n{WHO_HELP}",
                reply_markup=kb.cancel_to(f"tm:{team_id}:rcur_role:{role.key}"),
            )
            await cb.answer()
            return
        note = None
        if action == "rcur_del" and len(parts) > 4 and parts[4].isdigit():
            db.remove_role_curator(team_id, role.key, int(parts[4]))
            note = "Снял"
        text, markup = role_curators_view(team_id, role)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer(note)
        return

    if action == "roles":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await cb.message.edit_text(
            "<b>Роли команды</b>\nЖми на роль, чтобы поменять эмодзи/название/кол-во "
            "слотов, 🗑 — чтобы убрать.\n\n"
            "Тип роли: «🤝 Совмещаемая» — дополнительная роль, человек может стоять на ней "
            "вместе с основной ролью в тот же день (навык не нужен, стажёров нет, отдых основных ролей не сбрасывает). "
            "«Обычная» — основная роль, одна на человека в день.\n\n"
            "На основную роль ставится один ответственный и до одного стажёра автоматически.",
            reply_markup=kb.roles_menu(team_id),
        )
        await cb.answer()
        return

    if action == "role_combine":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        new_value = db.toggle_role_combine(team_id, arg)
        if new_value is None:
            await cb.answer("Роли уже нет", show_alert=True)
            await cb.message.edit_text("<b>Роли команды</b>", reply_markup=kb.roles_menu(team_id))
            return
        for sid in db.published_schedule_ids_for_role(team_id, arg):
            await sync_published_schedule(sid)
        await cb.message.edit_reply_markup(reply_markup=kb.roles_menu(team_id))
        await cb.answer(
            "Тип: 🤝 совмещаемая (дополнительная роль)" if new_value
            else "Тип: обычная роль"
        )
        return

    if action == "role_add":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await state.set_state(RoleForm.waiting)
        await state.update_data(team_id=team_id, role_key=None)
        await cb.message.edit_text(ROLE_HELP, reply_markup=kb.role_form_cancel(team_id))
        await cb.answer()
        return

    if action == "role_edit":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        role = db.role_by_key(team_id, arg)
        if not role:
            await cb.answer("Роли уже нет", show_alert=True)
            return
        await state.set_state(RoleForm.waiting)
        await state.update_data(team_id=team_id, role_key=arg)
        await cb.message.edit_text(
            f"Меняю «{esc(role.title)}».\n\n{ROLE_HELP}\n\n"
            f"Сейчас: {role.emoji} {esc(role.title)} {role.slots}",
            reply_markup=kb.role_form_cancel(team_id),
        )
        await cb.answer()
        return

    if action == "role_del":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        role = db.role_by_key(team_id, arg)
        if not role:
            await cb.answer("Роли уже нет", show_alert=True)
            await cb.message.edit_text("<b>Роли команды</b>", reply_markup=kb.roles_menu(team_id))
            return
        if confirmed:
            affected = db.delete_role(team_id, arg)
            for sid in affected:
                s_row = db.get_schedule_by_id(sid)
                if s_row and s_row["status"] == "published":
                    await sync_published_schedule(sid)
            await safe_edit(cb, "<b>Роли команды</b>", kb.roles_menu(team_id))
            await cb.answer("Удалил")
            return
        await safe_edit(
            cb,
            f"Удалить роль «{esc(role.title)}»?\n"
            "Навыки этой роли и будущие назначения на неё будут убраны, прошлая история сохранится.",
            reply_markup=kb.role_delete_confirm(team_id, arg),
        )
        await cb.answer()
        return

    if action == "curator":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await state.set_state(CuratorForm.waiting)
        await state.update_data(team_id=team_id)
        await cb.message.edit_text(CURATOR_HELP, reply_markup=kb.curator_form_cancel(team_id))
        await cb.answer()
        return

    if action == "service_time":
        if not can_manage(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if len(parts) > 3 and parts[3].isdigit() and 0 <= int(parts[3]) <= 6:
            weekday = int(parts[3])
            current = db.service_start_times(team_id).get(weekday)
            await state.set_state(ServiceTimeForm.waiting)
            await state.update_data(team_id=team_id, weekday=weekday)
            await cb.message.edit_text(
                f"<b>Начало события · {kb.WEEKDAYS[weekday]}</b>\n"
                f"Сейчас: {current or 'не задано'}.\n\n"
                "Пришли время как ЧЧ:ММ, например 10:00. От него автопилот считает "
                "публикацию. «выкл» — убрать этот день.",
                reply_markup=kb.cancel_to(f"tm:{team_id}:service_time"),
            )
            await cb.answer()
            return
        text, markup = service_time_view(team_id)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "service_time_clear":
        if not can_manage(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        if not (len(parts) > 3 and parts[3] == "yes"):
            await cb.message.edit_text(
                "Убрать время начала для всех дней?",
                reply_markup=kb.service_time_clear_confirm(team_id),
            )
            await cb.answer()
            return
        db.set_setting(team_id, "service_start_time", "")
        text, markup = service_time_view(team_id)
        await cb.message.edit_text(
            f"Время начала убрано для всех дней.\n\n{text}", reply_markup=markup
        )
        await cb.answer("Убрал все дни")
        return

    if action == "group":
        if not can_manage(team_id, cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        username = await ensure_bot_username()
        if not username:
            await cb.message.edit_text(
                "Бот ещё подключается к Telegram — попробуй эту кнопку через "
                "полминуты.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[[kb.back(f"tm:{team_id}:cat:settings")]]
                ),
            )
            await cb.answer()
            return
        team = db.get_team(team_id)
        PENDING_GROUP_LINK[cb.from_user.id] = ("link", team_id)
        note_pending("group", cb.from_user.id)
        linked = (
            f"привязана: {esc(team['group_chat_title'] or team['group_chat_id'])}"
            if team["group_chat_id"] else "не привязана"
        )
        await cb.message.edit_text(
            f"<b>Группа команды «{esc(team['name'])}»</b>\nСейчас {linked}.\n\n"
            "Жми кнопку — выберешь группу (или создашь новую), я сам в неё добавлюсь. "
            "Если бот там уже состоит — просто сделай его администратором вручную "
            "(в настройках группы), я это увижу сам и довяжу. Иначе я не увижу "
            "сообщения и не соберу людей.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="➕ Добавить бота в группу",
                    url=group_link_url("link", team_id, username),
                )],
                [kb.back(f"tm:{team_id}:cat:settings")],
            ]),
        )
        await cb.answer()
        return

    if action == "del":
        if not is_superadmin(cb.from_user.id):
            await cb.answer("Нет доступа", show_alert=True)
            return
        team = db.get_team(team_id)
        if not team:
            await cb.answer("Уже удалена", show_alert=True)
            return
        if confirmed:
            db.delete_team(team_id)
            await show_teams_screen(cb, cb.from_user.id)
            await cb.answer(f"«{team['name']}» удалена")
            return
        await cb.message.edit_text(
            f"Удалить команду «{esc(team['name'])}» целиком?\n\n"
            "Пропадут все люди, роли, расписания и настройки этой команды — без возврата.",
            reply_markup=kb.team_delete_confirm(team_id),
        )
        await cb.answer()
        return

    await cb.answer()


@router.message(RoleForm.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_role_input(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        await state.clear()
        await message.answer("У тебя больше нет прав суперадмина для этой настройки.")
        return
    data = await state.get_data()
    team_id, key = data.get("team_id"), data.get("role_key")
    parts = (message.text or "").split()
    if not parts:
        await message.answer("Не понял. " + ROLE_HELP)
        return
    emoji = parts[0]
    rest = parts[1:]
    slots = 1
    if rest and rest[-1].isdigit():
        slots = min(20, max(1, int(rest[-1])))
        rest = rest[:-1]
    title = (" ".join(rest) or emoji)[:40]
    if key:
        db.update_role(team_id, key, emoji=emoji, title=title, slots=slots, plural=title)
        roles = db.roles_for_team(team_id)
        for s in db.schedules_from(team_id, today_iso()):
            db.prune_responsible_slots(s["id"], [r for r in roles if r.key == key])
            if s["status"] == "published":
                await sync_published_schedule(s["id"])
        note = f"Поменял: {emoji} {esc(title)} ({slots})"
    else:
        db.add_role(team_id, emoji, title, slots, title)
        note = f"Добавил: {emoji} {esc(title)} ({slots})"
    await state.clear()
    await state.update_data(team_id=team_id)
    await message.answer(note, reply_markup=kb.roles_menu(team_id))


@router.message(CuratorForm.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_curator_input(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        return
    data = await state.get_data()
    team_id = data.get("team_id")
    tg_id = await resolve_tg_id(message, team_id)
    if tg_id is None:
        return
    db.set_team_curator(team_id, tg_id)
    await state.clear()
    await state.update_data(team_id=team_id)
    team = db.get_team(team_id)
    await message.answer(
        f"Куратор команды «{esc(team['name'])}» назначен.",
        reply_markup=kb.team_card(team_id),
    )


@router.message(ServiceTimeForm.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_service_time(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, weekday = data.get("team_id"), data.get("weekday")
    team = db.get_team(team_id) if team_id else None
    if (not team or weekday not in range(7)
            or not can_manage(team_id, message.from_user.id)):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await state.clear()
        await state.update_data(team_id=team_id)
        text, markup = service_time_view(team_id)
        await message.answer(text, reply_markup=markup)
        return
    if raw.lower() in {"выкл", "нет", "off", "-"}:
        db.set_service_start(team_id, weekday, None)
        note = f"{kb.WEEKDAYS[weekday]}: время убрано."
    else:
        hhmm = parse_clock(raw)
        if not hhmm:
            await message.answer("Не понял. Пришли время как ЧЧ:ММ, например 10:00.")
            return
        db.set_service_start(team_id, weekday, hhmm)
        note = f"{kb.WEEKDAYS[weekday]}: начало в {hhmm}."
    await state.clear()
    await state.update_data(team_id=team_id)
    for s in db.schedules_from(team_id, today_iso()):
        if s["status"] == "published":
            await sync_published_schedule(s["id"])
    text, markup = service_time_view(team_id)
    await message.answer(f"{note}\n\n{text}", reply_markup=markup)


@router.message(RoleCuratorForm.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_role_curator_input(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, key = data.get("team_id"), data.get("role_key")
    if team_id is None or not can_manage(team_id, message.from_user.id):
        await state.clear()
        return
    role = db.role_by_key(team_id, key)
    if not role:
        await state.clear()
        await state.update_data(team_id=team_id)
        await message.answer("Этой роли уже нет.", reply_markup=kb.role_curators_menu(team_id))
        return
    tg_id = await resolve_tg_id(message, team_id)
    if tg_id is None:
        return
    db.add_role_curator(team_id, key, tg_id)
    await state.clear()
    await state.update_data(team_id=team_id)
    team = db.get_team(team_id)
    try:
        await bot.send_message(
            tg_id,
            f"Тебя назначили куратором роли {role.emoji} «{esc(role.title)}» в команде "
            f"«{esc(team['name'])}». Открой /menu — там её расписание и люди.",
        )
    except Exception as e:
        log.warning("не отправил уведомление куратору роли %s: %s", tg_id, e)
    text, markup = role_curators_view(team_id, role)
    await message.answer(f"Готово: {esc(curator_name(tg_id))} — куратор роли.\n\n{text}", reply_markup=markup)
