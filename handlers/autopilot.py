"""Настройки автоматического режима команды. Автопилот и автопубликация всегда включены."""
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import auto
import db
import keyboards as kb
from access import can_manage, esc, is_superadmin, require_team, safe_edit
from handlers.common import (
    PENDING_GROUP_LINK, clear_pending_for_user, ensure_bot_username, group_link_url, note_pending,
)

log = logging.getLogger("media_bot")
router = Router()


def auto_text(team_id: int) -> str:
    day = db.main_service_day(team_id)
    start = db.service_start_times(team_id).get(day) or "не задано (00:00)"
    lead = db.get_int(team_id, "lead_days")
    chat = db.get_setting(team_id, "publish_chat_title") or db.get_setting(team_id, "publish_chat") or "не задан"
    return (
        "<b>⚙️ Настройки расписания</b>\n"
        f"Автопилот и публикация всегда включены: веду ближайшее событие "
        f"({kb.WEEKDAYS_FULL[day]}, начало {esc(start)}).\n"
        f"За {lead} дн. соберу, спрошу и опубликую расписание.\n"
        f"Чат: {esc(chat)}."
    )


async def open_chat_picker(cb: CallbackQuery, team_id: int):
    if not can_manage(team_id, cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    username = await ensure_bot_username()
    if not username:
        await safe_edit(
            cb,
            "Бот ещё подключается к Telegram — попробуй эту кнопку через полминуты.",
            InlineKeyboardMarkup(inline_keyboard=[[kb.back(f"tm:{team_id}:cat:settings")]]),
        )
        return

    clear_pending_for_user(cb.from_user.id)
    PENDING_GROUP_LINK[cb.from_user.id] = ("link", team_id)
    note_pending("group", cb.from_user.id)
    rows = [[InlineKeyboardButton(
        text="➕ Выбрать группу",
        url=group_link_url("link", team_id, username),
    )]]
    if db.get_setting(team_id, "publish_chat"):
        rows.append([kb.btn("🗑 Убрать чат", "a:chat:clear")])
    rows.append([kb.back(f"tm:{team_id}:cat:settings")])
    await safe_edit(
        cb,
        f"<b>Чат команды</b>\nСейчас: {esc(db.get_setting(team_id, 'publish_chat_title') or 'не выбран')}.\n\n"
        "Выбери или создай группу — бот привяжет её как чат команды и публикации. "
        "Для форума с темами напиши любое сообщение в нужной теме, чтобы выбрать тему.",
        InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data == "auto")
async def cb_auto(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    clear_pending_for_user(cb.from_user.id)
    await cb.answer()
    await safe_edit(cb, auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(cb.from_user.id)))


@router.callback_query(F.data.startswith("a:"))
async def cb_auto_set(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    parts = cb.data.split(":")
    what = parts[1] if len(parts) > 1 else ""
    value = parts[2] if len(parts) > 2 else None

    async def render_settings(alert: str | None = None, show_alert: bool = False, apply_auto: bool = False):
        await cb.answer(alert, show_alert=show_alert)
        await safe_edit(
            cb, auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(cb.from_user.id))
        )
        if apply_auto:
            try:
                await auto.create_due_schedules(team_id)
            except Exception as e:
                log.warning("не смог сразу применить настройки автопилота для команды %s: %s", team_id, e)

    if what in ("toggle", "pub"):
        db.set_setting(team_id, "auto_enabled", "1")
        db.set_setting(team_id, "auto_publish", "1")
        await render_settings("Автопилот и автопубликация всегда включены")
        return

    if what == "days" and value is None:
        await cb.answer()
        await safe_edit(
            cb,
            "<b>День события</b>\nВыбери день недели ближайшего события.",
            kb.days_menu(team_id),
        )
        return

    if what == "day" and value is not None:
        try:
            weekday = int(value)
        except ValueError:
            await cb.answer("Некорректный день", show_alert=True)
            return
        if not 0 <= weekday <= 6:
            await cb.answer("День недели от 0 до 6", show_alert=True)
            return
        db.set_main_service_day(team_id, weekday)
        await render_settings(f"День события: {kb.WEEKDAYS_FULL[weekday]}", apply_auto=True)
        return

    if what == "lead" and value is None:
        await cb.answer()
        await safe_edit(
            cb,
            "<b>За сколько дней собрать и опубликовать</b>\nОдин срок для всего расписания команды.",
            kb.choice_menu(
                "lead", [1, 2, 3, 4, 5, 7, 10], db.get_int(team_id, "lead_days"), "дн.", team_id=team_id
            ),
        )
        return

    if what == "lead":
        try:
            lead = int(value)
        except (TypeError, ValueError):
            await cb.answer("Некорректное число", show_alert=True)
            return
        if not 0 <= lead <= 30:
            await cb.answer("Допустимо от 0 до 30 дней", show_alert=True)
            return
        db.set_setting(team_id, "lead_days", lead)
        await render_settings(f"Сборка и публикация за {lead} дн.", apply_auto=True)
        return

    if what == "hours":
        await cb.answer("Отдельного таймера публикации больше нет")
        return

    if what == "chat" and value == "clear":
        clear_pending_for_user(cb.from_user.id)
        db.set_team_group(team_id, None, None)
        db.set_setting(team_id, "publish_thread_id", "")
        db.set_setting(team_id, "publish_thread_title", "")
        await render_settings("Чат публикации очищен")
        return

    if what == "chat":
        await open_chat_picker(cb, team_id)
        return

    await cb.answer()
