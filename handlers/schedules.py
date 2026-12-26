"""Карточка служения, лист, изменение слотов, публикация, стажёры и бронь на будущее."""
import logging
from datetime import date as date_cls

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
import keyboards as kb
import max_post
import scheduler
from config import MAX_API_URL, MAX_BOT_TOKEN, MAX_CA_FILE
from access import (
    can_manage, can_manage_role, can_view, esc, require_schedule_team,
    require_team, require_team_id, role_scope, safe_edit,
)
from app import bot
from assignments import (
    _retire_poll_messages, answer_lock, busy_conflict, clear_displaced_questions, close_person_poll,
    close_role_polls_if_staffed, ask_everyone, ask_person, curator_confirm_assignment,
    escalate_silent_assignments, publish_schedule, run_reminders,
    sync_published_schedule, sync_service_sheet,
)

log = logging.getLogger("media_bot")
router = Router()


def _norm_service_kind(raw) -> str:
    return "cleaning" if raw == "cleaning" else "main"


def _kind_suffix(service_kind: str) -> str:
    return ":cleaning" if service_kind == "cleaning" else ""


def _service_kind_at(parts: list[str], index: int) -> str:
    return _norm_service_kind(parts[index] if len(parts) > index else None)


async def show_nearest_card(cb: CallbackQuery, team_id: int, service_kind: str = "main"):
    iso = scheduler.nearest_service_date(team_id)
    await show_card(cb, team_id, iso, service_kind)


@router.callback_query(F.data == "sched")
async def cb_sched(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await cb.answer()
    await show_nearest_card(cb, team_id)


@router.callback_query(F.data == "history")
async def cb_history(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await cb.answer()
    await safe_edit(cb, "<b>Итоги служений</b>", kb.history_menu(team_id))


@router.callback_query(F.data.startswith("sh_nearest:"))
async def cb_sheet_nearest(cb: CallbackQuery, state: FSMContext):
    try:
        team_id = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    if not can_view(team_id, cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    iso = scheduler.nearest_service_date(team_id)
    await open_sheet(cb, team_id, iso, "main")


def card_text(team_id: int, iso: str, full: bool = True, service_kind: str = "main") -> str:
    service_kind = _norm_service_kind(service_kind)
    team = db.get_team(team_id)
    team_name = esc(team["name"]) if team else ""
    if service_kind == "cleaning":
        head = f"<b>🧹 Уборка · {team_name} · {scheduler.human_date(iso)}</b>"
    else:
        head = f"<b>{team_name} · {scheduler.human_date(iso)}</b>"

    s = db.get_schedule(team_id, iso, service_kind)
    if not s:
        return f"{head}\nРасписания ещё нет."

    rows_all = db.assignments_of(s["id"])
    body_lines = []
    visible = []

    def mark(a) -> str:
        if a["status"] == "vacant" or not a["person_id"]:
            return ""
        lock = " 🔒" if a["reserved"] else ""
        st = {"confirmed": " ✅", "pending": " ⏳"}.get(a["status"], "")
        return lock + st

    if service_kind == "cleaning":
        cleaning_rows = sorted(
            (r for r in rows_all if r["role"] == "cleaning" and r["kind"] == "responsible"),
            key=lambda r: r["slot"],
        )
        for index, a in enumerate(cleaning_rows or [None, None], start=1):
            who = esc(a["name"]) if a and a["person_id"] else "— пусто —"
            body_lines.append(f"🧹 Уборка {index}: {who}{mark(a) if a else ''}")
            if a:
                visible.append(a)
    else:
        for role in db.roles_for_team(team_id):
            if role.combine:
                continue
            leads = sorted(
                (a for a in rows_all if a["role"] == role.key and a["kind"] == "responsible"),
                key=lambda a: a["slot"],
            )
            trainees = [
                a for a in rows_all
                if a["role"] == role.key and a["kind"] == "trainee" and a["person_id"]
            ]
            if not leads and not trainees:
                continue
            lead_text = ", ".join(
                f"{esc(a['name']) if a['person_id'] else '— пусто —'}{mark(a)}" for a in leads
            )
            line = f"{role.emoji} {esc(role.title)}: {lead_text}"
            if trainees:
                line += " · 🌱 " + ", ".join(esc(a["name"]) for a in trainees)
            body_lines.append(line)
            visible.extend(leads)
            visible.extend(a for a in trainees if a["person_id"])

    if not body_lines:
        body_lines.append("Мест пока нет.")
    if s["description"]:
        body_lines.append(esc(s["description"]))

    confirmed = sum(1 for a in visible if a["status"] == "confirmed" and a["person_id"])
    waiting = sum(1 for a in visible if a["status"] == "pending" and a["person_id"])
    vacant = sum(1 for a in visible if a["status"] == "vacant" and a["kind"] != "trainee")
    return (
        f"{head}\n" + "\n".join(body_lines)
        + f"\nПодтвердили: {confirmed} · ждут: {waiting} · пусто: {vacant}"
    )


async def need_schedule(cb: CallbackQuery, team_id: int, iso: str, service_kind: str = "main"):
    service_kind = _norm_service_kind(service_kind)
    s = db.get_schedule(team_id, iso, service_kind)
    if not s:
        await cb.answer("Этого расписания пока нет — соберите его", show_alert=True)
        await show_card(cb, team_id, iso, service_kind)
    elif scheduler.service_started(team_id, iso):
        await cb.answer("Служение уже началось — менять можно только итоги", show_alert=True)
        await show_card(cb, team_id, iso, service_kind)
        return None
    return s


def card_view(team_id: int, iso: str, user_id: int, service_kind: str = "main") -> tuple:
    full = can_manage(team_id, user_id)
    return (
        card_text(team_id, iso, full, service_kind),
        kb.schedule_card(team_id, iso, full, service_kind, role_scope(team_id, user_id)),
    )


async def show_card(cb: CallbackQuery, team_id: int, iso: str, service_kind: str = "main"):
    service_kind = _norm_service_kind(service_kind)
    text, markup = card_view(team_id, iso, cb.from_user.id, service_kind)
    await safe_edit(cb, text, markup)


@router.callback_query(F.data.startswith("sc:"))
async def cb_card(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    await cb.answer()
    await show_card(cb, team_id, iso, service_kind)


class ScheduleDescription(StatesGroup):
    waiting = State()


@router.callback_query(F.data.startswith("sd:"))
async def cb_edit_description(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    if not await need_schedule(cb, team_id, iso, service_kind):
        return
    await state.clear()
    await state.set_state(ScheduleDescription.waiting)
    await state.update_data(team_id=team_id, iso=iso, service_kind=service_kind)
    await cb.answer()
    await safe_edit(
        cb,
        "Пришли описание к расписанию (до 1500 знаков). «очистить» — убрать.",
        kb.cancel_to(f"sc:{iso}:{team_id}{_kind_suffix(service_kind)}"),
    )


@router.message(ScheduleDescription.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_schedule_description(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, iso = data.get("team_id"), data.get("iso")
    service_kind = _norm_service_kind(data.get("service_kind"))
    await state.clear()
    if team_id:
        await state.update_data(team_id=team_id)
    if not team_id or not can_manage(team_id, message.from_user.id):
        await message.answer("Ввод отменён.")
        return
    value = (message.text or "").strip()[:1500]
    schedule = db.get_schedule(team_id, iso, service_kind)
    if not schedule:
        await message.answer("Этого расписания уже нет.")
        return
    if scheduler.service_started(team_id, iso):
        await message.answer("Служение уже началось — доступны только итоги.")
        return
    db.set_schedule_description(schedule["id"], None if value.lower() == "очистить" else value)
    try:
        await sync_published_schedule(schedule["id"])
    except Exception as e:
        log.warning("не смог синхронизировать описание %s: %s", schedule["id"], e)
    text, markup = card_view(team_id, iso, message.from_user.id, service_kind)
    await message.answer(text, reply_markup=markup)


def _parse_kind(raw: str):
    return {"r": "responsible", "t": "trainee"}.get(raw, raw if raw in {"responsible", "trainee"} else None)


@router.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    if scheduler.service_started(team_id, iso):
        await cb.answer("Служение уже началось — доступны только итоги", show_alert=True)
        return
    current = db.get_schedule(team_id, iso, service_kind)
    was_published = bool(current and current["status"] == "published")
    before_rows = db.assignments_of(current["id"]) if current else []
    sid = scheduler.build_draft(team_id, iso, keep_confirmed=True, kind=service_kind)
    if not was_published:
        db.set_schedule_status(sid, "polling")
    after_rows = db.assignments_of(sid)

    await cb.answer("Собрал расписание")
    try:
        await clear_displaced_questions(before_rows, after_rows)
        await ask_everyone(sid)
        if was_published:
            await sync_published_schedule(sid)
    except Exception as e:
        log.warning("не смог разослать вопросы после сборки %s: %s", sid, e)
    await show_card(cb, team_id, iso, service_kind)
    try:
        await sync_service_sheet(sid)
    except Exception as e:
        log.warning("не смог обновить лист %s: %s", sid, e)


@router.callback_query(F.data.startswith("as:"))
async def cb_ask_all(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return
    if s["status"] == "reserved":
        sid = scheduler.build_draft(team_id, iso, keep_confirmed=True, kind=service_kind)
    else:
        sid = s["id"]
    await cb.answer("Спрашиваю…")
    try:
        await ask_everyone(sid)
        await sync_published_schedule(sid)
    except Exception as e:
        log.warning("не смог спросить всех по %s: %s", sid, e)
    await show_card(cb, team_id, iso, service_kind)


@router.callback_query(F.data.startswith("rm:"))
async def cb_remind(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return
    await cb.answer("Проверяю молчунов…")
    try:
        await escalate_silent_assignments(schedule_id=s["id"])
        await run_reminders(s["id"])
    except Exception as e:
        log.warning("не смог выполнить напоминания %s: %s", s["id"], e)
    await show_card(cb, team_id, iso, service_kind)


@router.callback_query(F.data.startswith("pb:"))
async def cb_publish(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return
    sid = s["id"]
    if s["status"] == "reserved":
        sid = scheduler.build_draft(team_id, iso, keep_confirmed=True, kind=service_kind)
    await cb.answer("Публикую…")
    try:
        await publish_schedule(sid)
    except Exception as e:
        log.warning("публикация %s не удалась: %s", sid, e)
    await show_card(cb, team_id, iso, service_kind)


@router.callback_query(F.data.startswith("sh:"))
async def cb_sheet(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await open_sheet(cb, team_id, iso, service_kind)


async def open_sheet(cb: CallbackQuery, team_id: int, iso: str, service_kind: str = "main"):
    service_kind = _norm_service_kind(service_kind)
    sched = db.get_schedule(team_id, iso, service_kind)
    if not sched:
        await cb.answer("Сначала соберите расписание", show_alert=True)
        return
    sid = sched["id"]
    await cb.answer()
    if sched["sheet_message_id"] and sched["sheet_chat_id"]:
        try:
            await sync_service_sheet(sid)
        except Exception as e:
            log.warning("не смог обновить лист служения %s: %s", sid, e)
        return
    if service_kind == "cleaning":
        text = scheduler.render(sid, draft=True)
    else:
        text = scheduler.service_sheet_text(sid)
    target_chat = getattr(getattr(cb.message, "chat", None), "id", None) or cb.from_user.id
    try:
        msg = await bot.send_message(
            target_chat, f"<pre>{esc(text)}</pre>", parse_mode="HTML",
            reply_markup=kb.sheet_markup(team_id, iso, sid, service_kind),
        )
        db.save_sheet_message(sid, str(target_chat), msg.message_id)
    except Exception as e:
        log.warning("не смог открыть лист служения %s: %s", sid, e)


@router.callback_query(F.data.startswith("dl:"))
async def cb_delete(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    confirmed = False
    kind_raw = None
    if len(parts) > 3:
        if parts[3] == "yes":
            confirmed = True
            kind_raw = parts[4] if len(parts) > 4 else None
        elif parts[3] in ("main", "cleaning"):
            kind_raw = parts[3]
            confirmed = len(parts) > 4 and parts[4] == "yes"
    service_kind = _norm_service_kind(kind_raw)
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return
    if not confirmed:
        await cb.answer()
        title = "уборку" if service_kind == "cleaning" else "расписание"
        await safe_edit(
            cb,
            f"Удалить {title} на <b>{scheduler.human_date(iso)}</b>? Опубликованные посты этого расписания будут удалены.",
            kb.schedule_delete_confirm(team_id, iso, service_kind),
        )
        return

    posts = list(db.published_posts(s["id"]))
    questions = [a for a in db.assignments_of(s["id"]) if a["tg_id"] and a["message_id"]]
    polls = list(db.polls_of_schedule(s["id"]))
    sheet = (s["sheet_chat_id"], s["sheet_message_id"])
    db.delete_schedule(s["id"])
    await cb.answer("Удалил расписание")
    for question in questions:
        try:
            await bot.delete_message(question["tg_id"], question["message_id"])
        except Exception:
            log.debug("вопрос удалённого расписания уже недоступен")
    for poll in polls:
        await _retire_poll_messages(poll)
    if all(sheet):
        try:
            await bot.delete_message(sheet[0], sheet[1])
        except Exception:
            log.debug("лист удалённого расписания уже недоступен")
    for post in posts:
        if post["platform"] == "tg":
            try:
                await bot.delete_message(post["chat_id"], int(post["message_id"]))
            except Exception as e:
                log.warning("не смог удалить пост расписания %s: %s", post["message_id"], e)
        elif post["platform"] == "max":
            try:
                client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
                await client.delete_message(str(post["message_id"]))
            except Exception as e:
                log.warning("не смог удалить MAX-пост расписания: %s", e)
    await show_card(cb, team_id, iso, service_kind)


@router.callback_query(F.data.startswith("ch:"))
async def cb_change(cb: CallbackQuery, state: FSMContext):
    service_kind = _service_kind_at(cb.data.split(":"), 3)
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    if not await need_schedule(cb, team_id, iso, service_kind):
        return
    await state.clear()
    await state.update_data(team_id=team_id)
    if service_kind == "cleaning":
        text = f"<b>{scheduler.human_date(iso)}</b> — места уборки:"
        markup = kb.slots_menu(team_id, iso, service_kind="cleaning")
    else:
        text = f"<b>{scheduler.human_date(iso)}</b> — какое место меняем?"
        markup = kb.slots_menu(team_id, iso, role_scope(team_id, cb.from_user.id))
    await cb.answer()
    await safe_edit(cb, text, markup)


async def require_role(cb: CallbackQuery, team_id: int, role_key: str) -> bool:
    if can_manage_role(team_id, role_key, cb.from_user.id):
        return True
    await cb.answer("Это не твоя роль — её меняет куратор команды", show_alert=True)
    return False


@router.callback_query(F.data.startswith("cs:"))
async def cb_change_slot(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    if len(parts) < 5:
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    _, iso, role_key, raw_kind, slot_raw = parts[:5]
    try:
        slot = int(slot_raw)
        tid = int(parts[5]) if len(parts) > 5 else None
    except ValueError:
        await cb.answer("Некорректный слот", show_alert=True)
        return
    team_id = (
        await require_team_id(cb, state, tid, role_curator_ok=True)
        if tid is not None else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    service_kind = _service_kind_at(parts, 6)
    kind = _parse_kind(raw_kind)
    if kind is None or slot < 0:
        await cb.answer("Некорректный слот", show_alert=True)
        return
    if service_kind == "cleaning" and (role_key != "cleaning" or kind != "responsible"):
        await cb.answer("У уборки только два ответственных слота", show_alert=True)
        return
    role = db.role_by_key(team_id, role_key)
    if service_kind == "main" and not role:
        await cb.answer("Этой роли больше нет", show_alert=True)
        return
    if not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return
    title = esc(role.title) if role else "Уборка"
    candidates = scheduler.manual_candidates(team_id, role_key, kind, s["date"], s["id"], slot)
    if service_kind == "cleaning":
        candidates = [(item[0] if isinstance(item, tuple) else item, "") for item in candidates]
    current_row = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot),
        None,
    )
    if service_kind == "cleaning" and slot >= 2 and current_row is None:
        await cb.answer("В уборке только два места", show_alert=True)
        return
    head = f"<b>{title}</b> · {scheduler.human_date(s['date'])}"
    body = "\nКого поставить?" if candidates or current_row else "\nВсе люди уже заняты."
    await cb.answer()
    await safe_edit(
        cb,
        head + body,
        kb.candidates_menu(
            iso, role_key, kind, slot, candidates, team_id,
            current_assignment_id=current_row["id"] if current_row else None,
            service_kind=service_kind,
        ),
    )


@router.callback_query(F.data.startswith("cok:"))
async def cb_curator_confirm(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    try:
        aid, tid = int(parts[1]), int(parts[2])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    if not await require_team_id(cb, state, tid, role_curator_ok=True):
        return
    a = db.get_assignment(aid)
    if not a or a["team_id"] != tid:
        await cb.answer("Назначение не найдено", show_alert=True)
        return
    if not can_manage_role(tid, a["role"], cb.from_user.id):
        await cb.answer("Это не твоя роль", show_alert=True)
        return
    if a["status"] not in {"pending", "confirmed"} or not a["person_id"]:
        await cb.answer("Слот уже пуст или закрыт", show_alert=True)
        return
    if scheduler.service_started(tid, a["date"]):
        await cb.answer("Служение началось — используйте «Итоги»", show_alert=True)
        return
    sched = db.get_schedule_by_id(a["schedule_id"])
    service_kind = sched["kind"] if sched and "kind" in sched.keys() else "main"
    await cb.answer("Подтверждаю…")
    try:
        await curator_confirm_assignment(aid)
    except Exception as e:
        log.warning("не смог подтвердить назначение %s: %s", aid, e)
    await show_card(cb, tid, a["date"], service_kind)


@router.callback_query(F.data.startswith("cp:"))
async def cb_change_person(cb: CallbackQuery, state: FSMContext):
    await apply_change_person(cb, state)


async def apply_change_person(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    if len(parts) < 6:
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    _, iso, role_key, raw_kind, slot_raw, pid_raw = parts[:6]
    try:
        slot, pid = int(slot_raw), int(pid_raw)
    except ValueError:
        await cb.answer("Некорректные данные", show_alert=True)
        return
    tid = None
    if len(parts) > 6:
        try:
            tid = int(parts[6])
        except ValueError:
            await cb.answer("Некорректный id команды", show_alert=True)
            return
    team_id = (
        await require_team_id(cb, state, tid, role_curator_ok=True)
        if tid is not None else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    service_kind = _service_kind_at(parts, 7)
    kind = _parse_kind(raw_kind)
    if kind is None or slot < 0:
        await cb.answer("Некорректный слот", show_alert=True)
        return
    if service_kind == "cleaning" and (role_key != "cleaning" or kind != "responsible"):
        await cb.answer("У уборки только два ответственных слота", show_alert=True)
        return
    if service_kind == "main" and not db.role_by_key(team_id, role_key):
        await cb.answer("Этой роли больше нет", show_alert=True)
        return
    if not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso, service_kind)
    if not s:
        return

    retire_polls = []
    person = None
    async with answer_lock:
        rows_now = db.assignments_of(s["id"])
        current_assignment = next(
            (a for a in rows_now if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot),
            None,
        )
        was = current_assignment["person_id"] if current_assignment else None
        error = None
        if service_kind == "cleaning" and slot >= 2 and current_assignment is None:
            error = "В уборке только два места"
        if pid and error is None:
            person = db.get_person(pid)
            if not person or person["team_id"] != team_id or not person["active"]:
                error = "Этого человека нет в активном ростере команды"
        if error is None and pid and pid != was:
            conflict = busy_conflict(s, role_key, pid, except_id=current_assignment["id"] if current_assignment else None)
            if conflict:
                error = conflict

        if error:
            action_kind = "error"
            payload = error
        elif pid == 0:
            if current_assignment and was:
                db.vacate_assignment(current_assignment["id"])
                action_kind = "empty"
            else:
                action_kind = "same"
            payload = None
        elif pid == was:
            action_kind = "same"
            payload = current_assignment
        else:
            keep_reserved = bool(current_assignment and current_assignment["reserved"])
            if was:
                db.add_signal("manual_remove", was, role_key, iso)
            db.add_signal("manual_add", pid, role_key, iso)
            db.remove_decline(s["id"], pid, role_key)
            current_id = current_assignment["id"] if current_assignment else -1
            for old in rows_now:
                if old["person_id"] == pid and old["id"] != current_id:
                    if old["status"] == "pending" or (kind == "responsible" and old["kind"] == "trainee"):
                        db.vacate_assignment(old["id"])
            placed = db.place_person(
                s["id"], role_key, slot, pid, "pending",
                kind=kind, reserved=keep_reserved, source="curator",
            )
            for p in db.polls_of_schedule(s["id"]):
                if p["status"] == "pending" and current_assignment and p["assignment_id"] == current_assignment["id"] and p["person_id"] != pid:
                    db.set_poll_status(p["id"], "closed")
                    retire_polls.append(dict(p))
            action_kind = "placed"
            payload = placed["id"]

    if action_kind == "error":
        await cb.answer(payload, show_alert=True)
        return

    if action_kind == "empty":
        toast = "Снял человека со слота"
    elif action_kind == "same":
        toast = "Этот человек уже в слоте — статус сохранён"
    else:
        toast = f"Поставил: {person['name']}"
    await cb.answer(toast)

    try:
        for p in retire_polls:
            await _retire_poll_messages(p)
        if action_kind == "empty":
            await sync_published_schedule(s["id"])
            await sync_service_sheet(s["id"])
        elif action_kind == "placed":
            aid = payload
            await close_person_poll(s["id"], role_key, pid, kind)
            await ask_person(aid)
            await close_role_polls_if_staffed(s["id"], role_key)
            await sync_published_schedule(s["id"])
            await sync_service_sheet(s["id"])
    except Exception as e:
        log.warning("ошибка сетевых действий после ручной смены слота %s: %s", s["id"], e)
    await show_card(cb, team_id, iso, service_kind)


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
        if len(parts) > 3 and parts[3].isdigit() else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    role = db.role_by_key(team_id, role_key)
    if not role or role.combine:
        await cb.answer("Эта роль не принимает стажёров", show_alert=True)
        return
    s = db.get_schedule(team_id, iso, "main")
    if not s or scheduler.service_started(team_id, s["date"]):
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
    await cb.answer()
    await safe_edit(
        cb,
        f"Стажёр на роль {scheduler.role_display(team_id, role_key)} на {scheduler.human_date(s['date'])}:",
        kb.trainee_candidates_menu(iso, role_key, candidates, team_id),
    )


@router.callback_query(F.data.startswith("tp:"))
async def cb_add_trainee_person(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    _, iso, role_key, person_id_raw = parts[:4]
    team_id = (
        await require_team_id(cb, state, int(parts[4]), role_curator_ok=True)
        if len(parts) > 4 and parts[4].isdigit() else await require_team(cb, state, role_curator_ok=True)
    )
    if team_id is None:
        return
    try:
        pid = int(person_id_raw)
    except ValueError:
        await cb.answer("Некорректный человек", show_alert=True)
        return
    role = db.role_by_key(team_id, role_key)
    s = db.get_schedule(team_id, iso, "main")
    if not s or not role or role.combine or scheduler.service_started(team_id, s["date"]):
        await cb.answer("Этого расписания уже нет, дата прошла или роль не принимает стажёров", show_alert=True)
        return
    if not can_add_trainee(team_id, role_key, s["id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    person = db.get_person(pid)
    busy = db.busy_people(s["id"])
    if not person or person["team_id"] != team_id or pid in busy:
        await cb.answer("Этот человек уже занят на этот день или не из команды", show_alert=True)
        return
    async with answer_lock:
        slot = db.next_free_slot(s["id"], role_key, kind="trainee")
        placed = db.place_person(
            s["id"], role_key, slot, pid, "pending",
            kind="trainee", reserved=False, source="curator",
        )
        row_id = placed["id"]
    await cb.answer("Добавил стажёра")
    try:
        await ask_person(row_id)
        await sync_published_schedule(s["id"])
        await sync_service_sheet(s["id"])
    except Exception as e:
        log.warning("не смог оповестить нового стажёра %s: %s", row_id, e)
    await show_card(cb, team_id, iso, "main")


def reservation_candidates(team_id: int, iso: str, role_key: str, slot: int) -> list:
    s = db.get_schedule(team_id, iso, "main")
    rows = db.assignments_of(s["id"]) if s else []
    others = [a for a in rows if not (a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot)]
    combine_keys = {r.key for r in db.roles_for_team(team_id) if r.combine}
    busy = {a["person_id"] for a in others
            if a["person_id"] and a["role"] not in combine_keys and a["status"] in {"pending", "confirmed"}}
    same_role = {a["person_id"] for a in others if a["role"] == role_key and a["person_id"]}
    return scheduler.rank_candidates(team_id, role_key, iso, busy, same_role)


@router.callback_query(F.data.startswith("brm:"))
async def cb_booking_menu(cb: CallbackQuery, state: FSMContext):
    try:
        team_id = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    if not can_view(team_id, cb.from_user.id):
        await cb.answer("Нет доступа к команде", show_alert=True)
        return
    await state.clear()
    await state.update_data(team_id=team_id)
    await cb.answer()
    await safe_edit(
        cb,
        "<b>🔒 Бронь мест на будущее</b>\n"
        "Выбери дату — бронь сохранится до сборки этого дня.",
        kb.booking_dates_menu(team_id),
    )


@router.callback_query(F.data.startswith("br:") | F.data.startswith("bs:") | F.data.startswith("bp:"))
async def cb_reservation(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    try:
        team_id = int(parts[1])
        slot = int(parts[4]) if len(parts) > 4 else 0
        pid = int(parts[5]) if len(parts) > 5 else None
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    if not can_view(team_id, cb.from_user.id):
        await cb.answer("Нет доступа к команде", show_alert=True)
        return
    iso = parts[2]
    try:
        date_cls.fromisoformat(iso)
        if scheduler.service_started(team_id, iso):
            await cb.answer("Служение уже началось — доступны только итоги", show_alert=True)
            return
    except ValueError:
        await cb.answer("Некорректная дата", show_alert=True)
        return
    await state.clear()
    await state.update_data(team_id=team_id)
    action = parts[0]
    if action == "br":
        await cb.answer()
        await safe_edit(
            cb,
            f"<b>{scheduler.human_date(iso)}</b> — выбери место для брони.",
            kb.reservation_slots(team_id, iso, role_scope(team_id, cb.from_user.id)),
        )
        return
    role_key = parts[3]
    if not await require_role(cb, team_id, role_key):
        return
    role = db.role_by_key(team_id, role_key)
    if not role or role.combine or not 0 <= slot < role.slots:
        await cb.answer("Этого места уже нет", show_alert=True)
        return
    candidates = reservation_candidates(team_id, iso, role_key, slot)
    if action == "bs":
        await cb.answer()
        await safe_edit(
            cb,
            f"<b>{esc(role.title)}</b> на {scheduler.human_date(iso)}\nЗа кем забронировать?",
            kb.reservation_candidates(team_id, iso, role_key, slot, candidates),
        )
        return

    s = db.get_schedule(team_id, iso, "main")
    current = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot),
        None,
    ) if s else None
    if not pid:
        if current and current["reserved"]:
            async with answer_lock:
                db.vacate_assignment(current["id"])
        await cb.answer("Бронь снята")
        if current and current["reserved"]:
            try:
                await sync_published_schedule(current["schedule_id"])
            except Exception as e:
                log.warning("не смог синхронизировать пост после снятия брони: %s", e)
        await show_card(cb, team_id, iso, "main")
        return
    cand_ids = {p["id"] for p in candidates}
    if pid not in cand_ids and not (current and current["person_id"] == pid and current["reserved"]):
        await cb.answer("Человек занят, отказался или не умеет эту роль", show_alert=True)
        return
    if current and current["reserved"] and current["person_id"] == pid:
        await cb.answer("Место уже забронировано")
        await show_card(cb, team_id, iso, "main")
        return
    sid = s["id"] if s else db.create_schedule(team_id, iso, "main")
    async with answer_lock:
        status = "confirmed" if current and current["person_id"] == pid and current["status"] == "confirmed" else "pending"
        placed = db.place_person(sid, role_key, slot, pid, status, kind="responsible", reserved=True, source="curator")
        if not s or s["status"] == "reserved":
            db.set_schedule_status(sid, "reserved")
        aid = placed["id"]
    await cb.answer("Место забронировано")
    try:
        await close_person_poll(sid, role_key, pid)
        if s and s["status"] not in {"draft", "reserved"} and status == "pending":
            await ask_person(aid)
        await close_role_polls_if_staffed(sid, role_key)
        await sync_published_schedule(sid)
    except Exception as e:
        log.warning("не смог завершить бронь %s: %s", aid, e)
    await show_card(cb, team_id, iso, "main")
