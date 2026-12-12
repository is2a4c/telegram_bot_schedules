"""Карточка расписания, сборка, публикация, ручная замена, стажёры и бронь."""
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
    can_manage, can_manage_role, can_view, esc, require_schedule_team,
    require_team, require_team_id, role_scope,
)
from assignments import (
    answer_lock, busy_conflict, close_person_poll, close_role_polls_if_staffed,
    notify_auto_assigned, ask_everyone, ask_person, escalate_silent_assignments,
    publish_schedule, run_reminders, sync_published_schedule,
)
from config import REMIND_AFTER_HOURS
from notifications import sending_allowed

log = logging.getLogger("media_bot")
router = Router()

@router.callback_query(F.data == "sched")
async def cb_sched(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await cb.message.edit_text(
        "<b>Ближайшие служения</b>\nВыбери дату.\n"
        "<i>Дни служений настраиваются в автопилоте.</i>",
        reply_markup=kb.schedules_menu(team_id),
    )
    await cb.answer()


def card_text(team_id: int, iso: str, full: bool = True) -> str:
    s = db.get_schedule(team_id, iso)
    head = f"<b>{scheduler.human_date(iso)}</b>"
    if not s:
        if not full:
            return f"{head}\n\nРасписания ещё нет — его соберёт куратор команды или автопилот."
        return f"{head}\n\nРасписания ещё нет. Нажми «Собрать» — подберу людей сам."
    body = esc(scheduler.render(s["id"], draft=True))
    if s["status"] == "reserved":
        return f"<pre>{body}</pre>\n🔒 Места забронированы. Остальные роли заполнятся при сборке расписания."
    legend = "\n\n🔒 бронь · ✅ подтвердил · ⏳ ждёт ответа · ❌ отказался · ⚠️ некому"
    silent = {}
    for p in db.polls_of_schedule(s["id"]):
        if p["status"] == "pending" and p["message_id"]:
            silent[p["name"]] = max(silent.get(p["name"], 0), p["remind_count"])
    for a in db.assignments_of(s["id"]):
        if a["status"] == "pending" and a["remind_count"] and a["name"] not in silent:
            silent[a["name"]] = a["remind_count"]
    lines = [
        f"{esc(name)} — напомнил {count} раз(а)"
        for name, count in silent.items() if count
    ]
    tail = ("\n\n<b>Молчат:</b>\n" + "\n".join(lines)) if lines else ""
    return f"<pre>{body}</pre>{legend}{tail}"


async def need_schedule(cb: CallbackQuery, team_id: int, iso: str):
    """Достать расписание или честно сказать, что его больше нет."""
    s = db.get_schedule(team_id, iso)
    if not s:
        await cb.answer("Этого расписания уже нет — открой список заново", show_alert=True)
        await cb.message.edit_text(
            "<b>Ближайшие служения</b>\nВыбери дату.", reply_markup=kb.schedules_menu(team_id)
        )
    return s


def card_view(team_id: int, iso: str, user_id: int) -> tuple:
    """Текст и кнопки карточки расписания; куратору роли — без общих действий."""
    full = can_manage(team_id, user_id)
    return card_text(team_id, iso, full), kb.schedule_card(team_id, iso, full)


async def show_card(cb: CallbackQuery, team_id: int, iso: str):
    text, markup = card_view(team_id, iso, cb.from_user.id)
    await cb.message.edit_text(text, reply_markup=markup)


@router.callback_query(F.data.startswith("sc:"))
async def cb_card(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await show_card(cb, team_id, iso)
    await cb.answer()


class ScheduleDescription(StatesGroup):
    waiting = State()


@router.callback_query(F.data.startswith("sd:"))
async def cb_edit_description(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    if not await need_schedule(cb, team_id, iso):
        return
    await state.set_state(ScheduleDescription.waiting)
    await state.update_data(team_id=team_id, iso=iso)
    await cb.message.edit_text(
        "Пришли новое описание расписания. «очистить» — удалить описание.",
        reply_markup=kb.cancel_to(f"sc:{iso}:{team_id}"),
    )
    await cb.answer()


@router.message(ScheduleDescription.waiting)
async def on_schedule_description(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, iso = data.get("team_id"), data.get("iso")
    if not team_id or not can_manage(team_id, message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    schedule = db.get_schedule(team_id, iso)
    if not schedule:
        await state.clear()
        await message.answer("Этого расписания уже нет.")
        return
    db.set_schedule_description(
        schedule["id"], None if value.lower() == "очистить" else value
    )
    await state.clear()
    await sync_published_schedule(schedule["id"])
    text, markup = card_view(team_id, iso, message.from_user.id)
    await message.answer(text, reply_markup=markup)


def _parse_kind(raw: str) -> Optional[str]:
    return {"r": "responsible", "t": "trainee"}.get(
        raw, raw if raw in {"responsible", "trainee"} else None
    )


@router.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    current = db.get_schedule(team_id, iso)
    was_published = bool(current and current["status"] == "published")
    scheduler.build_draft(team_id, iso, keep_confirmed=True)
    if was_published:
        db.set_schedule_status(current["id"], "published")
        unconfirmed = {
            a["id"] for a in db.assignments_of(current["id"])
            if a["kind"] == "responsible" and a["status"] != "confirmed"
        }
        missing = scheduler.auto_assign_responsible(current["id"])
        if missing:
            names = ", ".join(scheduler.role_display(team_id, r) for r in missing)
            await show_card(cb, team_id, iso)
            await cb.answer(f"Нет кандидатов на роли: {names}. Пост не обновлён.", show_alert=True)
            return
        await notify_auto_assigned(current["id"], unconfirmed)
        await sync_published_schedule(current["id"])
    await show_card(cb, team_id, iso)
    await cb.answer("Пересобрал, подтверждённых не трогал" if current else "Собрал")


@router.callback_query(F.data.startswith("as:"))
async def cb_ask_all(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    if s["status"] == "reserved":
        scheduler.build_draft(team_id, iso, keep_confirmed=True)
    await cb.answer("Рассылаю…")
    sent = await ask_everyone(s["id"])
    await show_card(cb, team_id, iso)
    await cb.message.answer(
        f"Спросил {sent} чел."
        + (" Вопросы отложены до дневного времени." if not sending_allowed()
           else "" if sent else " Новых вопросов для отправки нет или люди недоступны.")
    )


@router.callback_query(F.data.startswith("rm:"))
async def cb_remind(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    await escalate_silent_assignments(schedule_id=s["id"])
    sent = await run_reminders(s["id"])
    await cb.answer(
        f"Напомнил {sent} чел." if sent
        else f"Некому: ждём {REMIND_AFTER_HOURS:g} ч. после вопроса или лимит исчерпан.",
        show_alert=not sent,
    )


@router.callback_query(F.data.startswith("pb:"))
async def cb_publish(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    if s["status"] == "reserved":
        await cb.answer("Сначала собери расписание", show_alert=True)
        return
    if s["status"] == "published":
        await sync_published_schedule(s["id"])
        await cb.answer("Обновил расписание")
        return
    try:
        ok = await publish_schedule(s["id"])
    except Exception as e:
        await cb.answer(f"В чат не ушло: {e}", show_alert=True)
        return
    if not ok:
        await cb.answer("Сначала закрой все роли ответственными", show_alert=True)
        return
    if not db.get_setting(team_id, "publish_chat"):
        await cb.message.answer(scheduler.render(s["id"], draft=False), parse_mode=None)
        await cb.answer("Чат не задан — скопируй текст выше")
        return
    await cb.answer("Отправил в чат")


@router.callback_query(F.data.startswith("dl:"))
async def cb_delete(cb: CallbackQuery, state: FSMContext):
    # подтверждение несёт team_id: пока оно открыто, кнопка уведомления
    # могла переключить текущую команду
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    if not cb.data.endswith(":yes"):
        team = db.get_team(team_id)
        await cb.message.edit_text(
            f"Удалить расписание «{esc(team['name'])}» на "
            f"<b>{scheduler.human_date(iso)}</b>?\n\n"
            "Пропадут назначения и ответы людей, кнопки в уже отправленных "
            "вопросах перестанут работать.",
            reply_markup=kb.schedule_delete_confirm(team_id, iso),
        )
        await cb.answer()
        return
    db.delete_schedule(s["id"])
    await cb.message.edit_text(
        "<b>Ближайшие служения</b>\nВыбери дату.", reply_markup=kb.schedules_menu(team_id)
    )
    await cb.answer("Удалил")


@router.callback_query(F.data.startswith("ch:"))
async def cb_change(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    if not await need_schedule(cb, team_id, iso):
        return
    await state.set_state(None)
    await cb.message.edit_text(
        f"<b>{scheduler.human_date(iso)}</b>\nКого меняем?",
        reply_markup=kb.slots_menu(team_id, iso, role_scope(team_id, cb.from_user.id)),
    )
    await cb.answer()


async def require_role(cb: CallbackQuery, team_id: int, role_key: str) -> bool:
    """Куратор роли меняет только слоты своих ролей."""
    if can_manage_role(team_id, role_key, cb.from_user.id):
        return True
    await cb.answer("Это не твоя роль — её меняет куратор команды", show_alert=True)
    return False


@router.callback_query(F.data.startswith("cs:"))
async def cb_change_slot(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    _, iso, role_key, raw_kind, slot = parts[:5]
    team_id = (
        await require_team_id(cb, state, int(parts[5]), role_curator_ok=True)
        if len(parts) > 5 else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    kind = _parse_kind(raw_kind)
    if kind is None or not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    busy = db.busy_people(s["id"])
    same_role_others = {
        a["person_id"] for a in db.assignments_of(s["id"])
        if a["role"] == role_key and a["kind"] == kind
        and a["slot"] != int(slot) and a["person_id"]
    }
    candidates = scheduler.rank_candidates(
        team_id, role_key, s["date"], busy, same_role_others, mastery=kind
    )
    role = db.role_by_key(team_id, role_key)
    title = esc(role.title if role else role_key)
    head = f"<b>{title}</b> на {scheduler.human_date(s['date'])}\n"
    if candidates:
        body = "Кого поставить? Я сразу спрошу его."
    else:
        skilled = [p for p in db.people_for_role(team_id, role_key, kind)
                   if p["id"] not in same_role_others]
        busy_skilled = [p for p in skilled if p["id"] in busy]
        if busy_skilled:
            names = ", ".join(esc(p["name"]) for p in busy_skilled)
            body = (
                f"Умеют «{title}», но в этот день уже заняты другим служением: {names}.\n"
                "Чтобы освободить кого-то — сними его с того служения, потом вернись сюда."
            )
        else:
            body = f"Пока никто не отмечен как умеющий «{title}» — отметь в «👥 Люди»."
    await cb.message.edit_text(
        head + body,
        reply_markup=kb.candidates_menu(iso, role_key, kind, int(slot), candidates, team_id),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("cp:"))
async def cb_change_person(cb: CallbackQuery, state: FSMContext):
    async with answer_lock:
        await apply_change_person(cb, state)


async def apply_change_person(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    _, iso, role_key, raw_kind, slot, pid = parts[:6]
    team_id = (
        await require_team_id(cb, state, int(parts[6]), role_curator_ok=True)
        if len(parts) > 6 else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    kind = _parse_kind(raw_kind)
    if kind is None or not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    slot, pid = int(slot), int(pid)
    if pid:
        person = db.get_person(pid)
        if not person or person["team_id"] != team_id:
            await cb.answer("Этого человека уже нет в команде", show_alert=True)
            return
    current_assignment = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot), None
    )
    was = current_assignment["person_id"] if current_assignment else None
    if pid and pid != was:
        conflict = busy_conflict(s, role_key, pid)
        if conflict:
            await cb.answer(f"Этот человек уже занят(а) другим служением в этот день: {conflict}", show_alert=True)
            return
    if was and was != pid:
        db.add_signal("manual_remove", was, role_key, iso)
    if pid == 0:
        db.put_assignment(s["id"], role_key, slot, None, "vacant", kind=kind)
        await show_card(cb, team_id, iso)
        await sync_published_schedule(s["id"])
        await cb.answer("Оставил пустым")
        return
    if was != pid:
        db.add_signal("manual_add", pid, role_key, iso)
    # ручной выбор куратора фиксируем как бронь, иначе его перебьёт первый ответивший
    db.put_assignment(
        s["id"], role_key, slot, pid, "pending", reserved=True, kind=kind,
    )
    if current_assignment:
        assignment_id = current_assignment["id"]
    else:
        assignment_id = next(
            x["id"] for x in db.assignments_of(s["id"])
            if x["role"] == role_key and x["kind"] == kind and x["slot"] == slot
        )
    await close_person_poll(s["id"], role_key, pid, kind)
    ok = await ask_person(assignment_id)
    await close_role_polls_if_staffed(s["id"], role_key)
    await show_card(cb, team_id, iso)
    await sync_published_schedule(s["id"])
    await cb.answer("Поставил и спросил" if ok else "Поставил, но написать не смог")


def can_add_trainee(team_id: int, role_key: str, schedule_id: int, user_id: int) -> bool:
    if can_manage_role(team_id, role_key, user_id):
        return True
    return any(
        a["role"] == role_key and a["kind"] == "responsible"
        and a["tg_id"] == user_id and a["status"] in {"pending", "confirmed"}
        for a in db.assignments_of(schedule_id)
    )


@router.callback_query(F.data.startswith("ta:"))
async def cb_add_trainee(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    _, iso, role_key = parts[:3]
    team_id = (
        await require_team_id(cb, state, int(parts[3]), role_curator_ok=True)
        if len(parts) > 3 else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    if not db.role_by_key(team_id, role_key):
        await cb.answer("Этой роли больше нет", show_alert=True)
        return
    s = db.get_schedule(team_id, iso)
    if not s or date_cls.fromisoformat(s["date"]) < date_cls.today():
        await cb.answer("Этого расписания уже нет или дата прошла", show_alert=True)
        return
    if not can_add_trainee(team_id, role_key, s["id"], cb.from_user.id):
        await cb.answer("Добавлять стажёров может ответственный или куратор", show_alert=True)
        return
    busy = db.busy_people(s["id"])
    candidates = scheduler.rank_candidates(
        team_id, role_key, s["date"], busy, db.declined_people(s["id"]), mastery="trainee",
    )
    await state.update_data(team_id=team_id)
    await cb.message.edit_text(
        f"Стажёр на роль {scheduler.role_display(team_id, role_key)} "
        f"на {scheduler.human_date(s['date'])}:",
        reply_markup=kb.trainee_candidates_menu(iso, role_key, candidates, team_id),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("tp:"))
async def cb_add_trainee_person(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    _, iso, role_key, person_id = parts[:4]
    team_id = (
        await require_team_id(cb, state, int(parts[4]), role_curator_ok=True)
        if len(parts) > 4 else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    s = db.get_schedule(team_id, iso)
    if (not s or not db.role_by_key(team_id, role_key)
            or date_cls.fromisoformat(s["date"]) < date_cls.today()):
        await cb.answer("Этого расписания уже нет или дата прошла", show_alert=True)
        return
    if not can_add_trainee(team_id, role_key, s["id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    person = db.get_person(int(person_id))
    if (not person or person["team_id"] != team_id
            or db.skill_level(person["id"], role_key) != "trainee"
            or person["id"] in db.busy_people(s["id"])):
        await cb.answer("Этот стажёр уже занят или не подходит", show_alert=True)
        return
    slot = db.next_trainee_slot(s["id"], role_key)
    curator = can_manage_role(team_id, role_key, cb.from_user.id)
    db.put_assignment(
        s["id"], role_key, slot, person["id"], "pending",
        reserved=curator, kind="trainee", source="curator" if curator else "auto",
    )
    assignment = next(
        a for a in db.assignments_of(s["id"])
        if a["role"] == role_key and a["kind"] == "trainee" and a["slot"] == slot
    )
    await ask_person(assignment["id"])
    await sync_published_schedule(s["id"])
    await show_card(cb, team_id, iso)
    await cb.answer("Добавил стажёра")


def reservation_candidates(team_id: int, iso: str, role_key: str, slot: int) -> list:
    s = db.get_schedule(team_id, iso)
    rows = db.assignments_of(s["id"]) if s else []
    others = [a for a in rows if (a["role"], a["slot"]) != (role_key, slot)]
    busy = {a["person_id"] for a in others
            if a["person_id"] and a["status"] in {"pending", "confirmed"}}
    same_role = {a["person_id"] for a in others if a["role"] == role_key and a["person_id"]}
    return scheduler.rank_candidates(team_id, role_key, iso, busy, same_role)


@router.callback_query(F.data.startswith("br:") | F.data.startswith("bs:") | F.data.startswith("bp:"))
async def cb_reservation(cb: CallbackQuery, state: FSMContext):
    async with answer_lock:
        await _apply_reservation(cb, state)


async def _apply_reservation(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    action, team_id, iso = parts[:3]
    team_id = int(team_id)
    if not can_view(team_id, cb.from_user.id):
        await cb.answer("Нет доступа к команде", show_alert=True)
        return
    if date_cls.fromisoformat(iso) < date_cls.today():
        await cb.answer("Эта дата уже прошла", show_alert=True)
        return
    await state.set_state(None)
    await state.update_data(team_id=team_id)
    if action == "br":
        await cb.message.edit_text(
            f"<b>{scheduler.human_date(iso)}</b>\nВыбери место для брони.",
            reply_markup=kb.reservation_slots(team_id, iso, role_scope(team_id, cb.from_user.id)),
        )
        await cb.answer()
        return
    role_key, slot = parts[3], int(parts[4])
    if not await require_role(cb, team_id, role_key):
        return
    role = db.role_by_key(team_id, role_key)
    if not role or not 0 <= slot < role.slots:
        await cb.answer("Этого места уже нет", show_alert=True)
        return
    candidates = reservation_candidates(team_id, iso, role_key, slot)
    if action == "bs":
        await cb.message.edit_text(
            f"<b>{esc(role.title)}</b> на {scheduler.human_date(iso)}\n"
            "За кем забронировать место? Бронь сохраняется при пересборке.\n"
            "Подтверждение запросим при рассылке вопросов; если опрос уже идёт — сразу.\n"
            + ("" if candidates else "Нет свободных людей с этим навыком."),
            reply_markup=kb.reservation_candidates(team_id, iso, role_key, slot, candidates),
        )
        await cb.answer()
        return
    pid = int(parts[5])
    s = db.get_schedule(team_id, iso)
    current = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot),
        None,
    ) if s else None
    if not pid:
        if current and current["reserved"]:
            db.put_assignment(s["id"], role_key, slot, None, "vacant", kind="responsible")
            await sync_published_schedule(s["id"])
        await show_card(cb, team_id, iso)
        await cb.answer("Бронь снята")
        return
    if pid not in {p["id"] for p in candidates}:
        await cb.answer("Человек уже занят, отказался или больше не умеет эту роль", show_alert=True)
        return
    if current and current["reserved"] and current["person_id"] == pid:
        await show_card(cb, team_id, iso)
        await cb.answer("Место уже забронировано")
        return
    sid = s["id"] if s else db.create_schedule(team_id, iso)
    if not s:
        db.set_schedule_status(sid, "reserved")
    status = "confirmed" if current and current["person_id"] == pid and current["status"] == "confirmed" else "pending"
    db.put_assignment(sid, role_key, slot, pid, status, reserved=True, kind="responsible")
    await close_person_poll(sid, role_key, pid)
    if s and s["status"] not in {"draft", "reserved"} and status == "pending":
        a = next(
            a for a in db.assignments_of(sid)
            if a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot
        )
        await ask_person(a["id"])
    await close_role_polls_if_staffed(sid, role_key)
    await show_card(cb, team_id, iso)
    await sync_published_schedule(sid)
    await cb.answer("Место забронировано")
