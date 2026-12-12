"""Обработчики экранов и форм чек-листов."""
import logging
from datetime import date as date_cls
from typing import Optional

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import keyboards as kb
import scheduler
from access import (
    can_edit_checklist, can_manage, can_manage_role, can_mark_on_date,
    can_see_checklist, can_view, esc, role_scope,
)
from checklists import (
    assigned_on_checklist, checklist_card_view, checklist_history_view,
    checklist_items_view, checklist_menu_entries, checklist_rule_view,
    checklist_view, clock_minutes, minutes_clock, next_checklist_status,
    notify_checklist_issue, parse_checklist_items, parse_clock,
    send_checklist_now, show_checklists_menu, team_service_start,
    visible_checklists,
)
from config import NOTIFICATION_END_HOUR, NOTIFICATION_START_HOUR

log = logging.getLogger("media_bot")
router = Router()

class ChecklistForm(StatesGroup):
    waiting_title = State()
    waiting_item = State()
    waiting_item_edit = State()
    waiting_time = State()
    waiting_before = State()


@router.callback_query(F.data.startswith("cl:"))
async def cb_checklists(cb: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    parts = cb.data.split(":")
    team_id = int(parts[1])
    action = parts[2] if len(parts) > 2 else None
    uid = cb.from_user.id
    if not db.get_team(team_id):
        await cb.answer("Команда уже удалена", show_alert=True)
        return

    if action is None:
        if not can_view(team_id, uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        await state.update_data(team_id=team_id)
        await show_checklists_menu(cb, team_id, uid)
        await cb.answer()
        return

    if action == "new":
        if not can_view(team_id, uid):
            await cb.answer("Нет доступа", show_alert=True)
            return
        scope = role_scope(team_id, uid)
        if len(parts) > 3:
            raw = parts[3]
            role_key = None if raw == "-" else raw
            if role_key is None:
                if not can_manage(team_id, uid):
                    await cb.answer("Общекомандный чек-лист создаёт куратор команды", show_alert=True)
                    return
            else:
                if not can_manage_role(team_id, role_key, uid):
                    await cb.answer("Это не твоя роль", show_alert=True)
                    return
                if not db.role_by_key(team_id, role_key):
                    await cb.answer("Роли уже нет", show_alert=True)
                    return
            await state.set_state(ChecklistForm.waiting_title)
            await state.update_data(team_id=team_id, checklist_role=role_key)
            target = "всей команды" if role_key is None else "этой роли"
            await cb.message.edit_text(
                f"<b>Новый чек-лист</b>\n\nПришли название для {target} — например, "
                "«Проверка перед служением».",
                reply_markup=kb.cancel_to(f"cl:{team_id}"),
            )
            await cb.answer()
            return
        roles = [r for r in db.roles_for_team(team_id)
                 if scope is None or r.key in scope]
        if not roles and scope is not None:
            await cb.answer("У тебя нет ролей", show_alert=True)
            return
        await cb.message.edit_text(
            "<b>Новый чек-лист</b>\n\nВыбери, к чему он относится.",
            reply_markup=kb.checklist_scope(team_id, roles, allow_teamwide=scope is None),
        )
        await cb.answer()
        return

    checklist_id = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else None
    checklist = db.get_checklist(checklist_id) if checklist_id else None
    if not checklist or checklist["team_id"] != team_id:
        await cb.answer("Чек-лист уже удалён", show_alert=True)
        return

    if action == "show":
        iso = parts[4] if len(parts) > 4 else None
        if (not can_see_checklist(team_id, checklist["role"], uid)
                and not assigned_on_checklist(team_id, checklist["role"], iso, uid)):
            await cb.answer("Нет доступа", show_alert=True)
            return
        aid = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        text, markup, _ = checklist_view(team_id, checklist, iso, uid, aid, page)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "mark":
        iso = parts[4] if len(parts) > 4 else ""
        item_id = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else None
        aid = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        page = int(parts[7]) if len(parts) > 7 and parts[7].isdigit() else 0
        schedule = db.get_schedule(team_id, iso) if iso else None
        if not schedule or not item_id:
            await cb.answer("Нет расписания на эту дату", show_alert=True)
            return
        if not can_mark_on_date(
            team_id, checklist["role"], schedule["id"], uid, iso
        ):
            if iso < date_cls.today().isoformat():
                await cb.answer("Прошлая дата — только просмотр", show_alert=True)
            else:
                await cb.answer(
                    "Отмечать может тот, кто служит на роли в этот день",
                    show_alert=True,
                )
            return
        items = db.checklist_state(checklist["id"], schedule["id"])
        item = next((i for i in items if i["id"] == item_id), None)
        if not item:
            await cb.answer("Пункт уже удалён", show_alert=True)
            return
        had_issues = db.checklist_issue_count(checklist["id"], schedule["id"]) > 0
        new_status = next_checklist_status(item["status"])
        if new_status:
            db.set_checklist_mark(item_id, schedule["id"], new_status, uid)
        else:
            db.clear_checklist_mark(item_id, schedule["id"])
        if new_status == "issue":
            actor = db.get_person_by_tg_id(uid)
            try:
                await notify_checklist_issue(
                    team_id, checklist, iso, schedule["id"], item, uid,
                    actor["name"] if actor else "куратор", aid, had_issues,
                )
            except Exception as e:
                log.warning("не предупредил о проблеме в чек-листе: %s", e)
        text, markup, _ = checklist_view(team_id, checklist, iso, uid, aid, page)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer({
            "ok": "✅ Проверено", "issue": "⚠️ Проблема",
            "na": "➖ Неприменимо", None: "⬜ Снял отметку",
        }[new_status])
        return

    if not can_edit_checklist(team_id, checklist["role"], uid):
        await cb.answer("Менять чек-лист может его куратор", show_alert=True)
        return

    if action == "card":
        text, markup = checklist_card_view(team_id, checklist)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "items":
        iso = parts[4] if len(parts) > 4 else None
        page = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
        text, markup = checklist_items_view(team_id, checklist, iso, page)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "rule":
        iso = parts[4] if len(parts) > 4 else None
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "history":
        text, markup = checklist_history_view(team_id, checklist)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "sendnow":
        iso = parts[4] if len(parts) > 4 else None
        if not iso or iso == "-":
            await cb.answer("Сначала выбери дату служения", show_alert=True)
            return
        sent, failed = await send_checklist_now(team_id, checklist, iso)
        if not sent and not failed:
            await cb.answer("На эту дату нет ответственных", show_alert=True)
            return
        text, markup = checklist_card_view(team_id, checklist)
        await cb.message.edit_text(text, reply_markup=markup)
        note = f"Отправлено: {sent}" + (f", не ушло: {failed}" if failed else "")
        try:
            weekday = date_cls.fromisoformat(iso).weekday()
        except ValueError:
            weekday = None
        if (weekday is not None
                and weekday not in db.checklist_weekdays(checklist)):
            note += " · вне выбранных дней: напоминаний и итога не будет"
        await cb.answer(note)
        return

    if action in {"order", "orderup", "orderdown", "itemup", "itemdown"}:
        if action == "order":
            iso = parts[4] if len(parts) > 4 else None
            page = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
            note = None
        else:
            item_id = (
                int(parts[4])
                if len(parts) > 4 and parts[4].isdigit() else None
            )
            iso = parts[5] if len(parts) > 5 else None
            page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
            item = db.get_checklist_item(item_id) if item_id else None
            if (not item or item["checklist_id"] != checklist["id"]
                    or item["archived"]):
                await cb.answer("Пункт уже удалён", show_alert=True)
                return
            delta = -1 if action in {"orderup", "itemup"} else 1
            if not db.move_checklist_item(item_id, delta):
                await cb.answer("Дальше некуда", show_alert=True)
                return
            note = "Порядок обновлён"
        text, markup = checklist_items_view(team_id, checklist, iso, page)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer(note)
        return

    if action == "copy":
        scope = role_scope(team_id, uid)
        roles = [r for r in db.roles_for_team(team_id)
                 if scope is None or r.key in scope]
        if not roles and scope is not None:
            await cb.answer("У тебя нет ролей", show_alert=True)
            return
        await cb.message.edit_text(
            f"<b>Копия «{esc(checklist['title'])}»</b>\n\nКуда скопировать? "
            "Правило отправки и отметки не копируются.",
            reply_markup=kb.checklist_copy_scope(
                team_id, checklist_id, roles, allow_teamwide=scope is None
            ),
        )
        await cb.answer()
        return

    if action == "copyto":
        raw = parts[4] if len(parts) > 4 else "-"
        role_key = None if raw == "-" else raw
        if role_key is None:
            if not can_manage(team_id, uid):
                await cb.answer(
                    "Общекомандный чек-лист создаёт куратор команды",
                    show_alert=True,
                )
                return
        else:
            if not can_manage_role(team_id, role_key, uid):
                await cb.answer("Это не твоя роль", show_alert=True)
                return
            if not db.role_by_key(team_id, role_key):
                await cb.answer("Роли уже нет", show_alert=True)
                return
        new_id = db.copy_checklist(checklist_id, role_key)
        if not new_id:
            await cb.answer("Не смог скопировать", show_alert=True)
            return
        copied = db.get_checklist(new_id)
        text, markup = checklist_card_view(team_id, copied)
        await cb.message.edit_text(
            "Копия создана. Правило отправки не скопировано.\n\n" + text,
            reply_markup=markup,
        )
        await cb.answer("Скопировал")
        return

    if action == "days":
        iso = parts[4] if len(parts) > 4 else None
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "daytoggle":
        iso = parts[4] if len(parts) > 4 else None
        weekday = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else -1
        if not 0 <= weekday <= 6:
            await cb.answer("Не понял день", show_alert=True)
            return
        days = db.checklist_weekdays(checklist)
        if weekday in days:
            if len(days) == 1:
                await cb.answer(
                    "Должен остаться хотя бы один день", show_alert=True
                )
                return
            days.discard(weekday)
        else:
            days.add(weekday)
        db.set_checklist_weekdays(checklist_id, days)
        checklist = db.get_checklist(checklist_id)
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "daysall":
        iso = parts[4] if len(parts) > 4 else None
        db.set_checklist_weekdays(checklist_id, set(range(7)))
        checklist = db.get_checklist(checklist_id)
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer("Теперь каждый день")
        return

    if action == "time":
        iso = parts[4] if len(parts) > 4 else None
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "time_fixed":
        iso = parts[4] if len(parts) > 4 else None
        await state.set_state(ChecklistForm.waiting_time)
        await state.update_data(
            team_id=team_id, checklist_id=checklist_id,
            checklist_iso=None if iso == "-" else iso,
        )
        await cb.message.edit_text(
            f"<b>{esc(checklist['title'])}</b>\n\nПришли время в формате ЧЧ:ММ, "
            f"например 09:30. Отправка будет в этот день в это время "
            f"(с {NOTIFICATION_START_HOUR:02d}:00 до {NOTIFICATION_END_HOUR - 1:02d}:59).",
            reply_markup=kb.cancel_to(f"cl:{team_id}:rule:{checklist_id}:{iso or '-'}"),
        )
        await cb.answer()
        return

    if action == "time_before":
        iso = parts[4] if len(parts) > 4 else None
        state_iso = None if iso in (None, "-") else iso
        times = db.service_start_times(team_id)
        listed = ", ".join(
            f"{kb.WEEKDAYS[wd]} {value}" for wd, value in sorted(times.items())
        )
        if state_iso:
            start = db.service_start_for(team_id, state_iso)
            if start:
                hint = f"Служение начинается в {start}."
            elif times:
                hint = (
                    f"На {scheduler.human_date(state_iso)} время начала не задано. "
                    f"Правило применю ко всем дням с временем: {listed}. "
                    "На этот день оно не сработает."
                )
                state_iso = None
            else:
                await cb.answer(
                    "Сначала задай «⏱ Начало служения» хотя бы для одного дня",
                    show_alert=True,
                )
                return
        else:
            if not times:
                await cb.answer(
                    "Сначала задай «⏱ Начало служения» хотя бы для одного дня",
                    show_alert=True,
                )
                return
            hint = f"Начало служения: {listed}."
        await state.set_state(ChecklistForm.waiting_before)
        await state.update_data(
            team_id=team_id, checklist_id=checklist_id, checklist_iso=state_iso,
        )
        await cb.message.edit_text(
            f"<b>{esc(checklist['title'])}</b>\n\n{hint} "
            "За сколько минут до начала присылать чек-лист? Пришли число, например 60.",
            reply_markup=kb.cancel_to(f"cl:{team_id}:rule:{checklist_id}:{iso or '-'}"),
        )
        await cb.answer()
        return

    if action == "time_off":
        iso = parts[4] if len(parts) > 4 else None
        db.set_checklist_time(checklist_id, None)
        checklist = db.get_checklist(checklist_id)
        text, markup = checklist_rule_view(team_id, checklist, iso)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer("Автоотправка отключена")
        return

    if action == "itemadd":
        iso = parts[4] if len(parts) > 4 else None
        page = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
        await state.set_state(ChecklistForm.waiting_item)
        await state.update_data(
            team_id=team_id, checklist_id=checklist_id,
            checklist_iso=None if iso == "-" else iso,
            checklist_page=page,
        )
        await cb.message.edit_text(
            f"<b>{esc(checklist['title'])}</b>\n\n"
            "Пришли текст пункта. Можно несколько — каждый с новой строки.",
            reply_markup=kb.cancel_to(
                f"cl:{team_id}:items:{checklist_id}:{iso or '-'}:{page}"
            ),
        )
        await cb.answer()
        return

    if action == "itemedit":
        item_id = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None
        iso = parts[5] if len(parts) > 5 else None
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        item = db.get_checklist_item(item_id) if item_id else None
        if (not item or item["checklist_id"] != checklist["id"]
                or item["archived"]):
            await cb.answer("Пункт уже удалён", show_alert=True)
            return
        await state.set_state(ChecklistForm.waiting_item_edit)
        await state.update_data(
            team_id=team_id, checklist_id=checklist_id, item_id=item_id,
            checklist_iso=None if iso == "-" else iso,
            checklist_page=page,
        )
        await cb.message.edit_text(
            f"<b>{esc(checklist['title'])}</b>\n\nСейчас: {esc(item['text'])}\n\n"
            "Пришли новый текст пункта.",
            reply_markup=kb.cancel_to(
                f"cl:{team_id}:items:{checklist_id}:{iso or '-'}:{page}"
            ),
        )
        await cb.answer()
        return

    if action == "itemdel":
        item_id = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None
        iso = parts[5] if len(parts) > 5 else None
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        item = db.get_checklist_item(item_id) if item_id else None
        if (not item or item["checklist_id"] != checklist["id"] or item["archived"]):
            await cb.answer("Пункт уже удалён", show_alert=True)
            return
        await cb.message.edit_text(
            f"Удалить пункт «{esc(item['text'])}»?\n\n"
            "Он исчезнет из текущих списков, но отметки прошлых дат сохранятся.",
            reply_markup=kb.checklist_item_delete_confirm(
                team_id, checklist_id, item_id, iso, page
            ),
        )
        await cb.answer()
        return

    if action == "itemdel_yes":
        item_id = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else None
        iso = parts[5] if len(parts) > 5 else None
        page = int(parts[6]) if len(parts) > 6 and parts[6].isdigit() else 0
        item = db.get_checklist_item(item_id) if item_id else None
        if not item or item["checklist_id"] != checklist["id"]:
            await cb.answer("Пункт уже удалён", show_alert=True)
            return
        db.delete_checklist_item(item_id)
        text, markup = checklist_items_view(team_id, checklist, iso, page)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer("Пункт удалён, история сохранена")
        return

    if action == "del":
        if len(parts) > 4 and parts[4] == "yes":
            db.delete_checklist(checklist_id)
            await show_checklists_menu(cb, team_id, uid, note="Чек-лист удалён.")
            await cb.answer("Удалил")
            return
        await cb.message.edit_text(
            f"Удалить чек-лист «{esc(checklist['title'])}» вместе со всеми пунктами и отметками?",
            reply_markup=kb.checklist_delete_confirm(team_id, checklist_id),
        )
        await cb.answer()
        return

    await cb.answer()


@router.callback_query(F.data.startswith("clr:"))
async def cb_assignment_checklists(cb: CallbackQuery):
    aid = int(cb.data.split(":")[1])
    a = db.get_assignment(aid)
    if not a or a["tg_id"] != cb.from_user.id:
        await cb.answer("Это не твоё служение", show_alert=True)
        return
    rows = db.checklists_for_role(a["team_id"], a["role"])
    if not rows:
        await cb.answer("По этому служению чек-листов пока нет", show_alert=True)
        return
    role = db.role_by_key(a["team_id"], a["role"])
    title = f"{role.emoji} {role.title}" if role else a["role"]
    await cb.message.answer(
        f"<b>✅ Чек-листы</b>\n{scheduler.human_date(a['date'])} · {esc(title)}\n\n"
        "Выбери чек-лист и отметь, что проверил.",
        reply_markup=kb.assignment_checklist_menu(aid, rows, a["team_id"], a["date"]),
    )
    await cb.answer()


@router.message(ChecklistForm.waiting_title)
async def on_checklist_title(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, role_key = data.get("team_id"), data.get("checklist_role")
    if team_id is None or not can_edit_checklist(team_id, role_key, message.from_user.id):
        await state.clear()
        return
    if role_key is not None and not db.role_by_key(team_id, role_key):
        await state.clear()
        await state.update_data(team_id=team_id)
        entries = checklist_menu_entries(
            team_id, visible_checklists(team_id, message.from_user.id)
        )
        await message.answer("Этой роли уже нет.", reply_markup=kb.checklists_menu(
            team_id, entries, can_create=True
        ))
        return
    title = (message.text or "").strip()
    if title.startswith("/"):
        await state.clear()
        await state.update_data(team_id=team_id)
        entries = checklist_menu_entries(
            team_id, visible_checklists(team_id, message.from_user.id)
        )
        await message.answer("<b>✅ Чек-листы</b>", reply_markup=kb.checklists_menu(
            team_id, entries, can_create=True
        ))
        return
    if not title:
        await message.answer("Пусто. Пришли название чек-листа.")
        return
    checklist_id = db.add_checklist(team_id, role_key, title[:80])
    await state.clear()
    await state.update_data(team_id=team_id)
    checklist = db.get_checklist(checklist_id)
    text, markup = checklist_card_view(team_id, checklist)
    await message.answer(
        "Чек-лист создан. Добавь пункты и настрой отправку.\n\n" + text,
        reply_markup=markup,
    )


@router.message(ChecklistForm.waiting_item)
async def on_checklist_item(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    checklist_id = data.get("checklist_id")
    iso = data.get("checklist_iso")
    page = data.get("checklist_page") or 0
    checklist = db.get_checklist(checklist_id) if checklist_id else None
    if (not checklist or checklist["team_id"] != team_id
            or not can_edit_checklist(team_id, checklist["role"], message.from_user.id)):
        await state.clear()
        return
    text_value = (message.text or "").strip()
    if text_value.startswith("/"):
        await finish_checklist_items(
            message, state, team_id, checklist, iso, page
        )
        return
    values = parse_checklist_items(text_value)
    if not values:
        await message.answer("Пусто. Пришли текст пункта.")
        return
    for value in values:
        db.add_checklist_item(checklist["id"], value[:200])
    note = f"Добавил пунктов: {len(values)}." if len(values) > 1 else ""
    await finish_checklist_items(
        message, state, team_id, checklist, iso, page, note
    )


@router.message(ChecklistForm.waiting_item_edit)
async def on_checklist_item_edit(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, checklist_id = data.get("team_id"), data.get("checklist_id")
    item_id = data.get("item_id")
    iso = data.get("checklist_iso")
    page = data.get("checklist_page") or 0
    checklist = db.get_checklist(checklist_id) if checklist_id else None
    item = db.get_checklist_item(item_id) if item_id else None
    if (not checklist or checklist["team_id"] != team_id or not item
            or item["checklist_id"] != checklist["id"]
            or not can_edit_checklist(team_id, checklist["role"], message.from_user.id)):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await finish_checklist_items(
            message, state, team_id, checklist, iso, page
        )
        return
    text_value = " ".join(raw.split())
    if not text_value:
        await message.answer("Пусто. Пришли новый текст пункта.")
        return
    db.update_checklist_item(item_id, text_value[:200])
    await finish_checklist_items(
        message, state, team_id, checklist, iso, page, "Пункт обновлён."
    )


async def finish_checklist_items(
    message: Message, state: FSMContext, team_id: int, checklist,
    iso: Optional[str], page: int = 0, note: str = "",
):
    await state.clear()
    await state.update_data(team_id=team_id)
    text, markup = checklist_items_view(team_id, checklist, iso, page)
    await message.answer(f"{note}\n\n{text}" if note else text, reply_markup=markup)


async def finish_checklist_rule(
    message: Message, state: FSMContext, team_id: int, checklist,
    iso: Optional[str], note: str = "",
):
    await state.clear()
    await state.update_data(team_id=team_id)
    text, markup = checklist_rule_view(team_id, checklist, iso)
    await message.answer(f"{note}\n\n{text}" if note else text, reply_markup=markup)


@router.message(ChecklistForm.waiting_time)
async def on_checklist_time(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, checklist_id = data.get("team_id"), data.get("checklist_id")
    iso = data.get("checklist_iso")
    checklist = db.get_checklist(checklist_id) if checklist_id else None
    if (not checklist or checklist["team_id"] != team_id
            or not can_edit_checklist(team_id, checklist["role"], message.from_user.id)):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await finish_checklist_rule(message, state, team_id, checklist, iso)
        return
    if raw.lower() in {"выкл", "нет", "off", "-"}:
        db.set_checklist_time(checklist["id"], None)
        await finish_checklist_rule(
            message, state, team_id, db.get_checklist(checklist["id"]), iso,
            "Автоотправка отключена.",
        )
        return
    hhmm = parse_clock(raw)
    if not hhmm:
        await message.answer("Не понял. Пришли время как ЧЧ:ММ, например 09:30.")
        return
    minutes = clock_minutes(hhmm)
    if not (NOTIFICATION_START_HOUR * 60 <= minutes < NOTIFICATION_END_HOUR * 60):
        await message.answer(
            f"Можно с {NOTIFICATION_START_HOUR:02d}:00 до "
            f"{NOTIFICATION_END_HOUR - 1:02d}:59."
        )
        return
    db.set_checklist_time(checklist["id"], hhmm)
    await finish_checklist_rule(
        message, state, team_id, db.get_checklist(checklist["id"]), iso,
        f"Готово: отправка в {hhmm}.",
    )


@router.message(ChecklistForm.waiting_before)
async def on_checklist_before(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, checklist_id = data.get("team_id"), data.get("checklist_id")
    iso = data.get("checklist_iso")
    checklist = db.get_checklist(checklist_id) if checklist_id else None
    if (not checklist or checklist["team_id"] != team_id
            or not can_edit_checklist(team_id, checklist["role"], message.from_user.id)):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await finish_checklist_rule(message, state, team_id, checklist, iso)
        return
    if raw.lower() in {"выкл", "нет", "off", "-"}:
        db.set_checklist_time(checklist["id"], None)
        await finish_checklist_rule(
            message, state, team_id, db.get_checklist(checklist["id"]), iso,
            "Автоотправка отключена.",
        )
        return
    if not raw.isdigit() or not 1 <= int(raw) <= 1440:
        await message.answer("Пришли число минут от 1 до 1440, например 60.")
        return
    minutes = int(raw)
    window_start = NOTIFICATION_START_HOUR * 60
    window_end = NOTIFICATION_END_HOUR * 60
    if iso:
        start = team_service_start(team_id, iso)
        if not start:
            await message.answer(
                "Сначала задай «⏱ Начало служения» для этого дня в карточке команды."
            )
            return
        due = clock_minutes(start) - minutes
        if due < 0:
            await message.answer(
                f"При начале в {start} это будет раньше полуночи. Уменьши число минут."
            )
            return
        if not (window_start <= due < window_end):
            advice = "Уменьши число минут." if due < window_start else "Увеличь число минут."
            await message.answer(
                f"Получится {minutes_clock(due)}, а бот отправляет с "
                f"{NOTIFICATION_START_HOUR:02d}:00 до {NOTIFICATION_END_HOUR - 1:02d}:59. "
                + advice
            )
            return
        note = (
            f"Готово: за {minutes} мин до служения на {scheduler.human_date(iso)}, "
            f"то есть в {minutes_clock(due)}."
        )
    else:
        times = db.service_start_times(team_id)
        if not times:
            await message.answer("Сначала задай «⏱ Начало служения» хотя бы для одного дня.")
            return
        valid, invalid = [], []
        for weekday, start in sorted(times.items()):
            due = clock_minutes(start) - minutes
            if due >= 0 and window_start <= due < window_end:
                valid.append((weekday, due))
            else:
                invalid.append((weekday, due))
        if not valid:
            await message.answer(
                "Ни один день не попадает в окно отправки "
                f"{NOTIFICATION_START_HOUR:02d}:00–{NOTIFICATION_END_HOUR - 1:02d}:59. "
                "Уменьши число минут или поправь время начала."
            )
            return
        note = "Готово: за %s мин. Сработает: %s." % (
            minutes,
            ", ".join(
                f"{kb.WEEKDAYS[weekday]} в {minutes_clock(due)}"
                for weekday, due in valid
            ),
        )
        if invalid:
            note += " Вне окна: " + ", ".join(
                kb.WEEKDAYS[weekday] + (
                    f" ({minutes_clock(due)})" if due >= 0 else ""
                )
                for weekday, due in invalid
            ) + "."
    db.set_checklist_before(checklist["id"], minutes)
    await finish_checklist_rule(
        message, state, team_id, db.get_checklist(checklist["id"]), iso, note,
    )
