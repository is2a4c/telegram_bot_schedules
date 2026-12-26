"""Настройки автоматического режима команды. Автопилот и автопубликация всегда включены."""
import logging

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import auto
import db
import keyboards as kb
from access import is_superadmin, require_team, safe_edit
from handlers.common import (
    PENDING_GROUP_LINK, clear_pending_for_user, ensure_bot_username, group_link_url, note_pending,
)

log = logging.getLogger("media_bot")
router = Router()


def auto_text(team_id: int) -> str:
    day = db.main_service_day(team_id)
    times = db.service_start_times(team_id)
    start_text = times.get(day) or "не задано (считаю от полуночи для публикации)"
    lead = db.get_int(team_id, "lead_days")
    hours = db.get_int(team_id, "publish_hours")
    chat = db.get_setting(team_id, "publish_chat_title") or db.get_setting(team_id, "publish_chat") or "не задан"
    clean_role = db.role_by_key(team_id, db.CLEAN_ROLE_KEY)
    clean_slots = clean_role.slots if clean_role else 0
    return (
        "<b>⚙️ Настройки служения</b>\n\n"
        "🤖 Автопилот и автопубликация <b>всегда включены</b> — бот сам ведёт "
        f"<b>только ближайшее служение ({kb.WEEKDAYS_FULL[day]})</b> и обновляет уже вышедший пост.\n"
        f"⏱ Начало: {start_text}. Брони на будущие даты хранятся и не пересобираются.\n"
        f"⏳ Собирать и спрашивать за {lead} дн. · Публиковать за {hours} ч.\n"
        f"🧹 Подсказка по местам уборки: {clean_slots} чел. (столько ещё желающих показывает пост; записаться можно и больше).\n"
        f"📢 Чат публикации: {chat}."
    )


@router.callback_query(F.data == "auto")
async def cb_auto(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    clear_pending_for_user(cb.from_user.id)
    await safe_edit(cb, auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(cb.from_user.id)))
    await cb.answer()


@router.callback_query(F.data.startswith("a:"))
async def cb_auto_set(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    parts = cb.data.split(":")
    what = parts[1] if len(parts) > 1 else ""
    value = parts[2] if len(parts) > 2 else None

    async def render_settings(alert: str | None = None, show_alert: bool = False):
        await safe_edit(cb, auto_text(team_id), kb.team_settings_menu(team_id, is_superadmin(cb.from_user.id)))
        if alert:
            await cb.answer(alert, show_alert=show_alert)
        else:
            await cb.answer()
        try:
            await auto.create_due_schedules(team_id)
            await auto.publish_due(team_id)
        except Exception as e:
            log.warning("не смог сразу применить настройки автопилота для команды %s: %s", team_id, e)

    if what in ("toggle", "pub"):
        db.set_setting(team_id, "auto_enabled", "1")
        db.set_setting(team_id, "auto_publish", "1")
        await render_settings("Автопилот и автопубликация всегда включены — выключать не нужно")
        return

    if what == "days" and value is None:
        await safe_edit(
            cb,
            "<b>День основного служения</b>\nВыбери день недели — бот собирает расписание только на ближайшее такое служение.",
            kb.days_menu(team_id),
        )
        await cb.answer()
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
        db.set_setting(team_id, "auto_enabled", "1")
        await render_settings(f"День основного служения: {kb.WEEKDAYS_FULL[weekday]}")
        return

    if what == "clean_slots":
        if value is None:
            clean_role = db.role_by_key(team_id, db.CLEAN_ROLE_KEY)
            cur = clean_role.slots if clean_role else 4
            await safe_edit(
                cb,
                "<b>Сколько человек показывать как норму уборки</b>\n"
                "Пост показывает, сколько ещё желающих нужно на уборку. Записаться можно и большему числу людей — кнопкой под постом или через куратора.",
                kb.choice_menu("clean_slots", [2, 4, 6, 8, 10, 12], cur, "чел."),
            )
            await cb.answer()
            return
        try:
            count = int(value)
        except ValueError:
            await cb.answer("Некорректное число", show_alert=True)
            return
        if not 1 <= count <= 30:
            await cb.answer("Допустимо от 1 до 30", show_alert=True)
            return
        if db.role_by_key(team_id, db.CLEAN_ROLE_KEY):
            db.update_role(team_id, db.CLEAN_ROLE_KEY, slots=count)
        await render_settings(f"Цель по уборке: {count} чел.")
        return

    if what == "lead" and value is None:
        await safe_edit(
            cb,
            "<b>За сколько дней собирать ближайшее служение</b>\nЧем раньше начнём — тем больше времени найти замену.",
            kb.choice_menu("lead", [1, 2, 3, 4, 5, 7, 10], db.get_int(team_id, "lead_days"), "дн."),
        )
        await cb.answer()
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
        await render_settings(f"Буду собирать за {lead} дн.")
        return

    if what == "hours" and value is None:
        await safe_edit(
            cb,
            "<b>За сколько часов до начала автоматически публиковать</b>",
            kb.choice_menu("hours", [3, 6, 12, 24, 36, 48], db.get_int(team_id, "publish_hours"), "ч."),
        )
        await cb.answer()
        return

    if what == "hours":
        try:
            hrs = int(value)
        except (TypeError, ValueError):
            await cb.answer("Некорректное число", show_alert=True)
            return
        if not 1 <= hrs <= 168:
            await cb.answer("Допустимо от 1 до 168 часов", show_alert=True)
            return
        db.set_setting(team_id, "publish_hours", hrs)
        await render_settings(f"Публикация за {hrs} ч. до начала")
        return

    if what == "chat" and value == "clear":
        clear_pending_for_user(cb.from_user.id)
        db.set_setting(team_id, "publish_chat", "")
        db.set_setting(team_id, "publish_chat_title", "")
        db.set_setting(team_id, "publish_thread_id", "")
        db.set_setting(team_id, "publish_thread_title", "")
        await render_settings("Чат публикации очищен — пришлю расписание кураторам")
        return

    if what == "chat":
        username = await ensure_bot_username()
        if not username:
            await safe_edit(
                cb,
                "Бот ещё подключается к Telegram — попробуй эту кнопку через полминуты.",
                InlineKeyboardMarkup(inline_keyboard=[[kb.back("auto")]]),
            )
            await cb.answer()
            return
        PENDING_GROUP_LINK[cb.from_user.id] = ("pub", team_id)
        note_pending("group", cb.from_user.id)
        rows = [[InlineKeyboardButton(
            text="➕ Добавить/сменить чат для публикации",
            url=group_link_url("pub", team_id, username),
        )]]
        if db.get_setting(team_id, "publish_chat"):
            rows.append([kb.btn("📥 Убрать чат публикации", "a:chat:clear")])
        rows.append([kb.back("auto")])
        await safe_edit(
            cb,
            "<b>Чат для публикации</b>\n\nЖми кнопку — выбери или создай чат, и добавь меня в него. "
            "Если бот уже там — повысь до администратора.\n\n"
            "Если это форум с темами — после выбора просто напиши что-нибудь прямо в нужной теме: я запомню её.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()
        return

    await cb.answer()

