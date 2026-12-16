"""Настройки автопилота команды."""
import logging
from datetime import date as date_cls

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import auto
import db
import keyboards as kb
from access import require_team
from handlers.common import PENDING_GROUP_LINK, ensure_bot_username, group_link_url

log = logging.getLogger("media_bot")
router = Router()

def auto_text(team_id: int) -> str:
    days = db.service_days(team_id)
    times = db.service_start_times(team_id)
    days_text = ", ".join(kb.WEEKDAYS_FULL[d] for d in days) if days else "не выбраны"
    start_text = ", ".join(
        f"{kb.WEEKDAYS[d]} {times[d]}" for d in days if d in times
    ) or "не задано"
    missing_days = {d for d in days if d not in times}
    for schedule in db.schedules_from(team_id, date_cls.today().isoformat())[:8]:
        weekday = date_cls.fromisoformat(schedule["date"]).weekday()
        if weekday not in times:
            missing_days.add(weekday)
    missing = [kb.WEEKDAYS[d] for d in sorted(missing_days)]
    status = "включён ✅" if db.get_flag(team_id, "auto_enabled") else "выключен"
    lines = [
        f"<b>Автопилот {status}</b>",
        "",
        f"Служения: {days_text}.",
        f"Начало служения: {start_text}.",
        f"За {db.get_int(team_id, 'lead_days')} дн. до служения я сам соберу расписание "
        "и спрошу каждого.",
        f"За {db.get_int(team_id, 'publish_hours')} ч. до начала служения — "
        + ("опубликую сам и уведомлю участников." if db.get_flag(team_id, "auto_publish")
           else "подготовлю расписание и спрошу тебя."),
    ]
    if missing:
        lines.append(
            f"⚠️ Нет времени начала: {', '.join(missing)}. "
            "Для этих дней считаю от полуночи."
        )
    lines.append("\nНажимай на строки, чтобы менять.")
    return "\n".join(lines)


@router.callback_query(F.data == "auto")
async def cb_auto(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
    await cb.answer()


@router.callback_query(F.data.startswith("a:"))
async def cb_auto_set(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    parts = cb.data.split(":")
    what = parts[1]
    value = parts[2] if len(parts) > 2 else None

    if what == "toggle":
        new = not db.get_flag(team_id, "auto_enabled")
        if new and not db.service_days(team_id):
            await cb.answer("Сначала выбери дни служений", show_alert=True)
            return
        db.set_setting(team_id, "auto_enabled", 1 if new else 0)
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
        await cb.answer("Автопилот включён" if new else "Автопилот выключен")
        if new:
            await auto.create_due_schedules(team_id)
            await auto.publish_due(team_id)
        return

    if what == "days" and value is None:
        await cb.message.edit_text(
            "<b>Дни служений</b>\nОтметь дни, когда бывает служение.",
            reply_markup=kb.days_menu(team_id),
        )
        await cb.answer()
        return

    if what == "day":
        chosen = set(db.service_days(team_id))
        chosen.symmetric_difference_update({int(value)})
        db.set_setting(team_id, "service_days", ",".join(str(x) for x in sorted(chosen)))
        await cb.message.edit_reply_markup(reply_markup=kb.days_menu(team_id))
        await cb.answer()
        return

    if what == "lead" and value is None:
        await cb.message.edit_text(
            "<b>За сколько дней собирать расписание</b>\n"
            "Чем раньше — тем больше времени найти замену.",
            reply_markup=kb.choice_menu(
                "lead", [2, 3, 4, 5, 7, 10], db.get_int(team_id, "lead_days"), "дн."
            ),
        )
        await cb.answer()
        return

    if what == "lead":
        db.set_setting(team_id, "lead_days", int(value))
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
        await cb.answer(f"Буду собирать за {value} дн.")
        return

    if what == "hours" and value is None:
        await cb.message.edit_text(
            "<b>За сколько часов до служения публиковать</b>",
            reply_markup=kb.choice_menu(
                "hours", [3, 6, 12, 24, 36, 48], db.get_int(team_id, "publish_hours"), "ч."
            ),
        )
        await cb.answer()
        return

    if what == "hours":
        db.set_setting(team_id, "publish_hours", int(value))
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
        await cb.answer(f"Публикация за {value} ч.")
        return

    if what == "pub":
        new = not db.get_flag(team_id, "auto_publish")
        db.set_setting(team_id, "auto_publish", 1 if new else 0)
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
        if new and not db.get_setting(team_id, "publish_chat"):
            await cb.answer("Буду публиковать сам: без чата — только в личку участникам", show_alert=True)
        else:
            await cb.answer("Буду публиковать сам" if new else "Буду спрашивать тебя")
        return

    if what == "chat" and value == "clear":
        db.set_setting(team_id, "publish_chat", "")
        db.set_setting(team_id, "publish_chat_title", "")
        db.set_setting(team_id, "publish_thread_id", "")
        db.set_setting(team_id, "publish_thread_title", "")
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
        await cb.answer("Буду показывать расписание в личке")
        return

    if what == "chat":
        username = await ensure_bot_username()
        if not username:
            await cb.message.edit_text(
                "Бот ещё подключается к Telegram — попробуй эту кнопку через "
                "полминуты.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back("auto")]]),
            )
            await cb.answer()
            return
        PENDING_GROUP_LINK[cb.from_user.id] = ("pub", team_id)
        rows = [[InlineKeyboardButton(
            text="➕ Добавить/сменить группу для публикации",
            url=group_link_url("pub", team_id, username),
        )]]
        if db.get_setting(team_id, "publish_chat"):
            rows.append([kb.btn("📥 Публиковать сюда, в личку", "a:chat:clear")])
        rows.append([kb.back("auto")])
        await cb.message.edit_text(
            "<b>Чат для публикации</b>\n\nЖми кнопку — Telegram сам предложит выбрать "
            "или создать чат, и добавит меня туда. Если бот уже там — просто "
            "повысь его до администратора (или добавь ещё раз через кнопку), я это увижу.\n\n"
            "Если это группа с темами (форум) — после этого просто напиши что-нибудь "
            "прямо в нужной теме, я её запомню и спрошу, как назвать.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await cb.answer()
        return

    await cb.answer()
