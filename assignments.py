"""Назначения, личные вопросы, предложения куратора, замены, напоминания и публикация."""
import asyncio
import json
import logging
from datetime import date as date_cls, datetime, timedelta
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import scheduler
from access import can_manage_role, esc
from app import CANT_SERVE, PERSON_KEYBOARD, bot
from config import ASSIGNMENT_SILENCE_HOURS, REMIND_AFTER_HOURS, REMIND_MAX
from notifications import local_now, sending_allowed
from notifier import _notify_person, _person_display, notify_team, publish_kwargs

log = logging.getLogger("media_bot")
router = Router()

_question_lock = asyncio.Lock()
_reminder_lock = asyncio.Lock()
answer_lock = asyncio.Lock()
_poll_lock = asyncio.Lock()


async def ask_person(assignment_id: int) -> bool:
    async with _question_lock:
        return await _ask_person(assignment_id)


async def ensure_person_keyboard(person_id: int, tg_id: int):
    """Один раз показать человеку статическую кнопку «Не смогу»."""
    if not tg_id or db.keyboard_sent(person_id):
        return
    try:
        await bot.send_message(
            tg_id,
            "Если не сможешь служить — просто нажми кнопку ниже. "
            "Писать руководителю не нужно.",
            reply_markup=PERSON_KEYBOARD,
        )
    except Exception:
        return
    db.mark_keyboard_sent(person_id)


def _needs_responsible_backup(schedule_id: int, person_id: int) -> bool:
    """Человек ещё может понадобиться ответственным на незакрытой роли."""
    rows = db.assignments_of(schedule_id)
    if any(a["person_id"] == person_id and a["kind"] == "responsible" for a in rows):
        return False
    open_roles = {
        a["role"] for a in rows
        if a["kind"] == "responsible" and a["status"] in {"pending", "vacant"}
    }
    if not open_roles:
        return False
    skilled_roles = {
        s["role"] for s in db.skills_of(person_id) if s["mastery"] == "responsible"
    }
    return any(
        role in open_roles and person_id not in db.declined_people(schedule_id, role)
        for role in skilled_roles
    )


async def _ask_ready_trainees(schedule_id: int) -> int:
    """Спросить стажёров, которых больше не держат как запасных на роли ответственных."""
    sent = 0
    for a in db.assignments_of(schedule_id):
        if (a["kind"] == "trainee" and a["status"] == "pending"
                and a["person_id"] and not a["asked_at"]):
            if await ask_person(a["id"]):
                sent += 1
            await asyncio.sleep(0.05)
    return sent


async def _ask_person(assignment_id: int) -> bool:
    """Спросить назначенного человека, сможет ли он служить. True — сообщение ушло."""
    a = db.get_assignment(assignment_id)
    if (not a or not a["person_id"] or a["status"] != "pending"
            or a["asked_at"] or a["date"] < date_cls.today().isoformat()):
        return False
    if (a["kind"] == "trainee" and not a["reserved"]
            and _needs_responsible_backup(a["schedule_id"], a["person_id"])):
        return False
    if not sending_allowed():
        db.defer_question(assignment_id, a["person_id"])
        return False
    existing_poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"])
    if existing_poll and existing_poll["status"] == "pending":
        db.mark_asked(
            assignment_id, local_now().isoformat(timespec="seconds"),
            existing_poll["message_id"],
        )
        return True
    db.forget_deferred_question(assignment_id)
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    if not a["tg_id"]:
        await notify_team(
            a["team_id"],
            f"⚠️ {esc(a['name'])} не нажимал «Старт» у бота — спроси его сам "
            f"про «{title}» на {scheduler.human_date(a['date'])}.",
            role=a["role"],
        )
        return False
    text = _invitation_text(a["team_id"], a["role"], a["kind"], a["date"], a["person_id"])
    try:
        msg = await bot.send_message(
            a["tg_id"], text,
            reply_markup=kb.ask_keyboard(assignment_id),
        )
    except Exception as e:
        log.warning("не отправил %s: %s", a["name"], e)
        await notify_team(
            a["team_id"],
            f"⚠️ Не смог написать {esc(a['name'])} — скорее всего, он не нажимал «Старт». "
            "Спроси его сам.",
            role=a["role"],
        )
        return False
    message_id = msg.message_id if isinstance(msg.message_id, int) else None
    db.mark_asked(
        assignment_id, local_now().isoformat(timespec="seconds"), message_id
    )
    return True


def _invitation_text(team_id: int, role_key: str, kind: str, iso_date: str, person_id: int) -> str:
    role = db.role_by_key(team_id, role_key)
    title = role.title if role else role_key
    role_name = title[:1].lower() + title[1:]
    who = "стажёром" if kind == "trainee" else "ответственным"
    text = (
        f"Ты назначен {who} за {esc(role_name)} на {scheduler.human_date(iso_date)}. "
        "Подтверди участие, если сможешь."
    )
    gap_text = scheduler.missed_services_text(db.service_gaps(team_id, iso_date).get(person_id, 0))
    return f"{text} {gap_text}" if gap_text else text


def poll_keyboard(poll_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Смогу", callback_data=f"bq:{poll_id}:yes"),
        InlineKeyboardButton(text="❌ Не смогу", callback_data=f"bq:{poll_id}:no"),
    ]])


def _poll_target_open(poll) -> bool:
    if poll["assignment_id"]:
        target = db.get_assignment(poll["assignment_id"])
        return bool(target and target["status"] in {"pending", "vacant"})
    if poll["kind"] == "responsible":
        return bool(scheduler.open_slots(poll["schedule_id"], poll["role"]))
    return any(
        a["role"] == poll["role"] and a["kind"] == "trainee" and a["status"] == "pending"
        for a in db.assignments_of(poll["schedule_id"])
    )


async def send_poll(poll_id: int) -> bool:
    """Отправить вопрос «кто сможет» одному кандидату. True — сообщение ушло."""
    poll = db.get_poll(poll_id)
    if not poll or poll["status"] != "pending" or poll["message_id"]:
        return False
    if not sending_allowed():
        return False
    if not _poll_target_open(poll):
        db.set_poll_status(poll_id, "closed")
        return False
    role = db.role_by_key(poll["team_id"], poll["role"])
    title = role.title if role else poll["role"]
    human = scheduler.human_date(poll["date"])
    if not poll["tg_id"]:
        db.set_poll_status(poll_id, "closed")
        await notify_team(
            poll["team_id"],
            f"⚠️ {esc(poll['name'])} не нажимал «Старт» у бота — спроси его сам "
            f"про «{title}» на {human}.",
            role=poll["role"],
        )
        return False
    text = _invitation_text(
        poll["team_id"], poll["role"], poll["kind"], poll["date"], poll["person_id"]
    )
    try:
        msg = await bot.send_message(poll["tg_id"], text, reply_markup=poll_keyboard(poll_id))
    except Exception as e:
        log.warning("не отправил %s: %s", poll["name"], e)
        db.set_poll_status(poll_id, "closed")
        await notify_team(
            poll["team_id"],
            f"⚠️ Не смог написать {esc(poll['name'])} — скорее всего, он не нажимал «Старт». "
            "Спроси его сам.",
            role=poll["role"],
        )
        return False
    db.set_poll_message(poll_id, msg.message_id)
    return True


async def ask_everyone(schedule_id: int) -> int:
    async with _poll_lock:
        return await _ask_everyone(schedule_id)


async def _ask_everyone(schedule_id: int) -> int:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return 0
    sent = 0
    for a in db.assignments_of(schedule_id):
        if (a["kind"] == "responsible" and a["status"] == "pending"
                and a["person_id"] and not a["asked_at"]):
            if await ask_person(a["id"]):
                sent += 1
            await asyncio.sleep(0.05)
    sent += await _ask_ready_trainees(schedule_id)
    if sched["status"] != "published":
        db.set_schedule_status(schedule_id, "polling")
    return sent


async def offer_candidate(
    schedule_id: int, role_key: str, kind: str, person_id: int,
    assignment_id: Optional[int] = None,
) -> bool:
    async with _poll_lock:
        sched = db.get_schedule_by_id(schedule_id)
        if not sched or sched["date"] < date_cls.today().isoformat():
            return False
        if person_id in db.declined_people(schedule_id):
            return False
        rows = db.assignments_of(schedule_id)
        target = (
            db.get_assignment(assignment_id) if assignment_id
            else next(
                (a for a in rows
                 if a["role"] == role_key and a["kind"] == kind
                 and a["status"] in {"pending", "vacant"}),
                None,
            )
        )
        if not target or target["status"] not in {"pending", "vacant"}:
            return False
        role = db.role_by_key(sched["team_id"], role_key)
        for a in rows:
            if not (a["person_id"] == person_id and a["id"] != target["id"]
                    and (a["status"] == "confirmed" or a["reserved"])):
                continue
            if a["role"] == role_key:
                return False
            other_role = db.role_by_key(sched["team_id"], a["role"])
            if role and role.combine or other_role and other_role.combine:
                continue
            return False
        existing = db.poll_for(schedule_id, role_key, person_id, kind)
        if existing and existing["status"] == "pending":
            if existing["assignment_id"] != target["id"]:
                if assignment_id:
                    return False
                db.reopen_poll(existing["id"], target["id"])
            if existing["message_id"]:
                return True
            return await send_poll(existing["id"])
        if existing:
            db.reopen_poll(existing["id"], target["id"])
            poll_id = existing["id"]
        else:
            poll_id = db.create_poll(
                schedule_id, role_key, person_id, kind=kind, assignment_id=target["id"],
            )
        return await send_poll(poll_id)


async def escalate_silent_assignments(
    now: Optional[datetime] = None, schedule_id: Optional[int] = None
) -> int:
    if not sending_allowed():
        return 0
    now = now or local_now()
    silent_before = (now - timedelta(hours=ASSIGNMENT_SILENCE_HOURS)).isoformat(timespec="seconds")
    rows = db.pending_escalations(silent_before, date_cls.today().isoformat(), schedule_id)
    sent = 0
    for a in rows:
        try:
            await bot.send_message(
                a["tg_id"],
                f"Напоминаю: ты назначен на {scheduler.human_date(a['date'])}. "
                "Подтверди участие, если сможешь.",
                reply_markup=kb.ask_keyboard(a["id"]),
            )
        except Exception as e:
            log.warning("не отправил эскалацию %s: %s", a["id"], e)
            continue
        db.mark_escalated(a["id"], now.isoformat(timespec="seconds"))
        busy = {
            row["person_id"] for row in db.assignments_of(a["schedule_id"])
            if row["person_id"] and row["id"] != a["id"]
            and row["status"] in {"pending", "confirmed"}
        }
        candidates = scheduler.rank_candidates(
            a["team_id"], a["role"], a["date"], busy,
            db.declined_people(a["schedule_id"]) | {a["person_id"]},
            mastery="trainee" if a["kind"] == "trainee" else "responsible",
        )
        await notify_team(
            a["team_id"],
            f"⚠️ {esc(a['name'])} молчит более {ASSIGNMENT_SILENCE_HOURS:g} ч. "
            f"на {scheduler.human_date(a['date'])} — роль "
            f"«{esc(scheduler.role_display(a['team_id'], a['role']))}». "
            "Можно предложить роль другим:",
            markup=kb.offer_candidates(
                a["id"], a["role"], a["kind"], candidates, a["date"], a["team_id"]
            ),
            role=a["role"],
        )
        sent += 1
    return sent


@router.callback_query(F.data.startswith("of:"))
async def cb_offer_candidate(cb: CallbackQuery):
    _, assignment_id, person_id = cb.data.split(":")
    assignment = db.get_assignment(int(assignment_id))
    if not assignment or not can_manage_role(
        assignment["team_id"], assignment["role"], cb.from_user.id
    ):
        await cb.answer("Это не твоя роль", show_alert=True)
        return
    ok = await offer_candidate(
        assignment["schedule_id"], assignment["role"], assignment["kind"],
        int(person_id), assignment_id=assignment["id"],
    )
    await cb.answer("Предложил" if ok else "Этот человек уже не подходит", show_alert=not ok)


def _clear_provisional(sched, person_id: int, keep_assignment_id: int) -> list:
    """Освободить прочие черновые назначения человека после его «смогу»."""
    cleared = []
    for a in db.assignments_of(sched["id"]):
        if (a["id"] != keep_assignment_id and a["person_id"] == person_id
                and a["status"] == "pending" and not a["reserved"]):
            role = db.role_by_key(sched["team_id"], a["role"])
            if role and role.combine:
                continue
            db.put_assignment(
                sched["id"], a["role"], a["slot"], None, "vacant", kind=a["kind"],
            )
            cleared.append(a)
    return cleared


def busy_conflict(sched, role_key: str, person_id: int,
                   except_id: Optional[int] = None) -> Optional[str]:
    target_role = db.role_by_key(sched["team_id"], role_key)
    for a in db.assignments_of(sched["id"]):
        if (a["person_id"] != person_id or a["id"] == except_id
                or (a["status"] != "confirmed" and not a["reserved"])):
            continue
        if a["role"] == role_key:
            return "Ты уже занят(а) другим служением в этот день."
        if target_role and target_role.combine:
            continue
        other_role = db.role_by_key(sched["team_id"], a["role"])
        if other_role and other_role.combine:
            continue
        return "Ты уже занят(а) другим служением в этот день."
    return None


async def _delete_poll_messages(poll):
    for mid in (poll["message_id"], poll["reminder_message_id"]):
        if not mid:
            continue
        try:
            await bot.delete_message(poll["tg_id"], mid)
        except Exception:
            pass


async def _close_poll(poll):
    await _delete_poll_messages(poll)
    db.set_poll_status(poll["id"], "closed")


async def close_person_poll(
    schedule_id: int, role_key: str, person_id: int, kind: str = "responsible"
):
    """Перед адресным вопросом убрать общий вопрос, чтобы не было двух кнопок."""
    poll = db.poll_for(schedule_id, role_key, person_id, kind)
    if poll and poll["status"] == "pending":
        await _close_poll(poll)


async def close_role_polls_if_staffed(schedule_id: int, role_key: str):
    """Все слоты ответственных заняты — висящие предложения на них больше не нужны."""
    if scheduler.open_slots(schedule_id, role_key):
        return
    for p in db.polls_of_schedule(schedule_id):
        if p["role"] == role_key and p["kind"] == "responsible" and p["status"] == "pending":
            await _close_poll(p)


async def _close_losing_polls(
    sched, role_key: str, winner_id: int,
    winner_poll_id: Optional[int] = None, target_assignment_id: Optional[int] = None,
):
    for p in db.polls_of_schedule(sched["id"]):
        if p["status"] != "pending" or p["id"] == winner_poll_id:
            continue
        if (p["person_id"] == winner_id
                or (target_assignment_id is not None and p["assignment_id"] == target_assignment_id)
                or (target_assignment_id is None and p["role"] == role_key)):
            await _close_poll(p)


async def ask_next_replacement(
    schedule_id: int, role_key: str, slot: int, kind: str = "responsible"
) -> bool:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or sched["date"] < date_cls.today().isoformat():
        return False
    role = db.role_by_key(sched["team_id"], role_key)
    title = role.title if role else role_key
    human = scheduler.human_date(sched["date"])
    busy = db.busy_people(schedule_id)
    same_role = {
        a["person_id"] for a in db.assignments_of(schedule_id)
        if a["role"] == role_key and a["kind"] == kind and a["slot"] != slot and a["person_id"]
    }
    candidates = scheduler.rank_candidates(
        sched["team_id"], role_key, sched["date"], busy,
        db.declined_people(schedule_id) | same_role, mastery=kind,
    )
    for person in candidates:
        poll = db.poll_for(schedule_id, role_key, person["id"], kind)
        if poll and poll["status"] in {"pending", "yes", "no"}:
            continue
        db.put_assignment(
            schedule_id, role_key, slot, person["id"], "pending", kind=kind,
        )
        a = next(
            x for x in db.assignments_of(schedule_id)
            if x["role"] == role_key and x["slot"] == slot and x["kind"] == kind
        )
        if await ask_person(a["id"]):
            await notify_team(
                sched["team_id"],
                f"🔄 Ищу замену на «{title}» {human}: спрашиваю {esc(person['name'])}.",
                role=role_key,
            )
            await sync_published_schedule(schedule_id)
            return True
        if any(q["assignment_id"] == a["id"] for q in db.deferred_questions()):
            await sync_published_schedule(schedule_id)
            return False
        db.put_assignment(schedule_id, role_key, slot, None, "vacant", kind=kind)
    db.put_assignment(schedule_id, role_key, slot, None, "vacant", kind=kind)
    await notify_team(
        sched["team_id"],
        f"🚨 На «{title}» {human} больше некого спросить. Нужно решить вручную.",
        markup=kb.open_schedule(sched["team_id"], sched["date"]),
        role=role_key,
    )
    await sync_published_schedule(schedule_id)
    return False


async def _apply_poll_yes(poll, cb: CallbackQuery):
    sched = db.get_schedule_by_id(poll["schedule_id"])
    if not sched or sched["date"] < date_cls.today().isoformat():
        await _close_poll(poll)
        await cb.answer("Это служение уже прошло", show_alert=True)
        return
    role = db.role_by_key(sched["team_id"], poll["role"])
    if not role:
        await _close_poll(poll)
        await cb.answer("Этой роли больше нет", show_alert=True)
        return
    if poll["person_id"] not in {
        p["id"] for p in db.people_for_role(sched["team_id"], poll["role"], poll["kind"])
    }:
        db.set_poll_status(poll["id"], "closed")
        await cb.message.edit_text("⚠️ Кажется, ты больше не отмечен(а) на это служение.")
        await cb.answer()
        return
    target = (
        db.get_assignment(poll["assignment_id"]) if poll["assignment_id"]
        else next(
            (a for a in db.assignments_of(sched["id"])
             if a["role"] == poll["role"] and a["kind"] == poll["kind"]
             and a["status"] in {"pending", "vacant"}),
            None,
        )
    )
    if not target or target["status"] not in {"pending", "vacant"}:
        await _close_poll(poll)
        await cb.answer("Место уже заняли", show_alert=True)
        return
    conflict = busy_conflict(sched, poll["role"], poll["person_id"], except_id=target["id"])
    if conflict:
        db.set_poll_status(poll["id"], "closed")
        await cb.message.edit_text(f"⚠️ {conflict}")
        await cb.answer()
        return

    db.put_assignment(
        sched["id"], poll["role"], target["slot"], poll["person_id"], "confirmed",
        reserved=target["reserved"], kind=poll["kind"], source=target["source"],
    )
    a = next(
        x for x in db.assignments_of(sched["id"])
        if x["role"] == poll["role"] and x["kind"] == poll["kind"] and x["slot"] == target["slot"]
    )
    if poll["message_id"] and cb.message.message_id != poll["message_id"]:
        try:
            await bot.delete_message(poll["tg_id"], poll["message_id"])
        except Exception:
            pass
    await _confirm_assignment(a, cb, winner_poll_id=poll["id"])
    await cb.answer("Записал")


async def _confirm_assignment(a, cb: CallbackQuery, winner_poll_id: Optional[int] = None):
    sched = db.get_schedule_by_id(a["schedule_id"])
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    human = scheduler.human_date(a["date"])
    db.set_assignment_status(a["id"], "confirmed")
    db.add_signal("confirm", a["person_id"], a["role"], a["date"])
    cleared = _clear_provisional(sched, a["person_id"], a["id"])
    poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"])
    if poll and poll["status"] == "pending":
        db.set_poll_status(poll["id"], "yes")
        await _delete_poll_messages(poll)
    await _close_losing_polls(
        sched, a["role"], a["person_id"],
        winner_poll_id=winner_poll_id, target_assignment_id=a["id"],
    )
    try:
        await cb.message.edit_text(
            f"{cb.message.html_text}\n\n✅ Записал: ты служишь <b>{title}</b> {human}. Спасибо!",
        )
    except TelegramBadRequest:
        pass
    await ensure_person_keyboard(a["person_id"], a["tg_id"])
    await notify_team(
        a["team_id"], f"✅ {esc(a['name'])} подтвердил «{title}» на {human}.", role=a["role"]
    )
    if a["kind"] == "responsible":
        await _ask_ready_trainees(a["schedule_id"])
    await sync_published_schedule(a["schedule_id"])
    for old in cleared:
        old_title = db.role_by_key(old["team_id"], old["role"])
        await notify_team(
            old["team_id"],
            f"↩️ {esc(a['name'])} подтвердил другую роль — освободилось место "
            f"«{old_title.title if old_title else old['role']}». Ищу замену.",
            role=old["role"],
        )
        await ask_next_replacement(
            old["schedule_id"], old["role"], old["slot"], old["kind"]
        )


async def _decline_assignment(a) -> str:
    """Освободить место человека, запомнить отказ и уведомить команду."""
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    human = scheduler.human_date(a["date"])
    db.add_decline(a["schedule_id"], a["person_id"], a["role"])
    db.add_signal("decline", a["person_id"], a["role"], a["date"])
    db.forget_deferred_question(a["id"])
    if a["status"] == "pending":
        db.set_assignment_status(a["id"], "declined")
        db.put_assignment(
            a["schedule_id"], a["role"], a["slot"], None, "vacant", kind=a["kind"],
        )
    poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"])
    if poll and poll["status"] == "pending":
        db.set_poll_status(poll["id"], "no")
        await _delete_poll_messages(poll)
    await notify_team(
        a["team_id"], f"🔄 {esc(a['name'])} не может «{title}» на {human}. Ищу замену.",
        role=a["role"],
    )
    return f"Понял, {human} тебя не ставим на «{title}»."


async def _apply_poll_no(poll, cb: CallbackQuery):
    sched = db.get_schedule_by_id(poll["schedule_id"])
    human = scheduler.human_date(poll["date"])
    db.set_poll_status(poll["id"], "no")
    assigned = False
    if sched:
        for a in db.assignments_of(sched["id"]):
            if (a["role"] == poll["role"] and a["kind"] == poll["kind"]
                    and a["person_id"] == poll["person_id"] and a["status"] == "pending"):
                assigned = True
                await _decline_assignment(a)
    if not assigned:
        db.add_decline(poll["schedule_id"], poll["person_id"], poll["role"])
        db.add_signal("decline", poll["person_id"], poll["role"], poll["date"])
    await cb.message.edit_text(f"❌ Понял, {human} тебя не ставим.")
    await cb.answer()
    if not sched:
        return
    if db.pending_polls_for_role(sched["id"], poll["role"], poll["kind"]):
        await sync_published_schedule(sched["id"])
        return
    for a in db.assignments_of(sched["id"]):
        if (a["role"] == poll["role"] and a["kind"] == poll["kind"]
                and a["status"] == "vacant"):
            await ask_next_replacement(sched["id"], poll["role"], a["slot"], poll["kind"])


@router.callback_query(F.data.startswith("bq:"))
async def on_poll_answer(cb: CallbackQuery):
    _, pid, verdict = cb.data.split(":")
    async with answer_lock:
        poll = db.get_poll(int(pid))
        if not poll:
            await cb.answer("Этот вопрос уже неактуален", show_alert=True)
            return
        if poll["tg_id"] != cb.from_user.id:
            await cb.answer("Этот вопрос не тебе", show_alert=True)
            return
        if poll["status"] != "pending":
            await cb.answer("Ты уже ответил(а) на этот вопрос", show_alert=True)
            return
        if verdict == "yes":
            await _apply_poll_yes(poll, cb)
        else:
            await _apply_poll_no(poll, cb)


@router.callback_query(F.data.startswith("ans:"))
async def on_answer(cb: CallbackQuery):
    async with answer_lock:
        await _handle_answer(cb)


async def _handle_answer(cb: CallbackQuery):
    _, aid, verdict = cb.data.split(":")
    a = db.get_assignment(int(aid))
    if not a:
        await cb.answer("Это назначение уже неактуально", show_alert=True)
        return
    if a["tg_id"] != cb.from_user.id:
        # Кнопка помнит слот, а не человека: после «Пересобрать», ручной замены
        # или отказа в слоте может стоять уже другой. Если нажавший стоит на
        # этой же роли в этот день в другом слоте — вопрос про то же самое.
        mine = next(
            (x for x in db.assignments_of(a["schedule_id"])
             if x["role"] == a["role"] and x["tg_id"] == cb.from_user.id),
            None,
        )
        if not mine:
            await cb.answer(
                "Этот вопрос уже неактуален: на это служение поставили другого.",
                show_alert=True,
            )
            try:
                await cb.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
            return
        a = db.get_assignment(mine["id"])
    if a["status"] != "pending":
        await cb.answer("Ты уже отвечал на этот вопрос", show_alert=True)
        return

    if verdict == "yes":
        sched = db.get_schedule_by_id(a["schedule_id"])
        conflict = (
            busy_conflict(sched, a["role"], a["person_id"], except_id=a["id"])
            if sched else None
        )
        if conflict:
            db.put_assignment(
                a["schedule_id"], a["role"], a["slot"], None, "vacant", kind=a["kind"],
            )
            await cb.message.edit_text(f"⚠️ {conflict}")
            await cb.answer(conflict, show_alert=True)
            await ask_next_replacement(a["schedule_id"], a["role"], a["slot"], a["kind"])
            return
        await _confirm_assignment(a, cb)
        await cb.answer()
        return

    human = scheduler.human_date(a["date"])
    await _decline_assignment(a)
    await cb.message.edit_text(f"{cb.message.html_text}\n\n❌ Понял, {human} тебя не ставим.")
    await cb.answer()
    await ask_next_replacement(a["schedule_id"], a["role"], a["slot"], a["kind"])


async def _send_reminder_batch(rows, callback_prefix: str):
    lines = [f"{esc(rows[0]['name'])}, напоминаю про служение 🙏", ""]
    buttons = []
    for row in rows:
        role = db.role_by_key(row["team_id"], row["role"])
        title = role.title if role else row["role"]
        label = f"{scheduler.human_date(row['date'])} · {title}"
        lines.append(esc(label))
        buttons.append([
            InlineKeyboardButton(text=f"✅ {label}", callback_data=f"{callback_prefix}:{row['id']}:yes"),
            InlineKeyboardButton(text=f"❌ {title}", callback_data=f"{callback_prefix}:{row['id']}:no"),
        ])
    lines.extend(["", "Ответь, пожалуйста — если не сможешь, я успею найти замену."])
    try:
        msg = await bot.send_message(
            rows[0]["tg_id"], "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    except Exception as e:
        log.warning("напоминание не ушло %s: %s", rows[0]["name"], e)
        return None
    for row in rows:
        if row["remind_count"] + 1 >= REMIND_MAX:
            role = db.role_by_key(row["team_id"], row["role"])
            role_text = f"{role.emoji} {role.title}" if role else row["role"]
            await notify_team(
                row["team_id"],
                f"🔔 {esc(row['name'])} молчит про «{esc(role_text)}» на "
                f"{scheduler.human_date(row['date'])}. Дальше не тревожу — стоит спросить лично.",
                role=row["role"],
            )
    return msg


async def send_reminder(rows) -> bool:
    if not sending_allowed():
        return False
    if await _send_reminder_batch(rows, "ans") is None:
        return False
    now = local_now().isoformat(timespec="seconds")
    for a in rows:
        db.mark_reminded(a["id"], now)
    return True


async def send_poll_reminder(rows) -> bool:
    if not sending_allowed():
        return False
    alive = [p for p in rows if _poll_target_open(p)]
    for p in rows:
        if p not in alive:
            db.set_poll_status(p["id"], "closed")
    if not alive:
        return False
    msg = await _send_reminder_batch(alive, "bq")
    if msg is None:
        return False
    now = local_now().isoformat(timespec="seconds")
    for p in alive:
        db.mark_poll_reminded(p["id"], now, msg.message_id)
    return True


async def run_reminders(schedule_id: int = None) -> int:
    async with _reminder_lock:
        if not sending_allowed():
            return 0
        now = local_now()
        silent_before = (now - timedelta(hours=REMIND_AFTER_HOURS)).isoformat(timespec="seconds")
        today = date_cls.today().isoformat()
        rows = db.pending_reminders(
            now.isoformat(timespec="seconds"), silent_before, today, REMIND_MAX,
        )
        if schedule_id is not None:
            rows = [r for r in rows if r["schedule_id"] == schedule_id]
        # у кого уже есть вопрос всем желающим, того не напоминаем дважды
        polled = db.pending_poll_keys()
        rows = [
            r for r in rows
            if (r["schedule_id"], r["role"], r["kind"], r["person_id"]) not in polled
        ]
        grouped = {}
        for a in rows:
            grouped.setdefault(a["tg_id"], []).append(a)
        sent = 0
        for group in grouped.values():
            if await send_reminder(group):
                sent += 1
            await asyncio.sleep(0.05)

        poll_rows = db.pending_poll_reminders(
            now.isoformat(timespec="seconds"), silent_before, today, REMIND_MAX,
        )
        if schedule_id is not None:
            poll_rows = [r for r in poll_rows if r["schedule_id"] == schedule_id]
        grouped = {}
        for p in poll_rows:
            grouped.setdefault(p["tg_id"], []).append(p)
        for group in grouped.values():
            if await send_poll_reminder(group):
                sent += 1
            await asyncio.sleep(0.05)
        return sent


async def flush_deferred_questions():
    for item in db.deferred_questions():
        if not sending_allowed():
            return
        a = db.get_assignment(item["assignment_id"])
        if (a and a["person_id"] == item["person_id"] and a["status"] == "pending"
                and not a["asked_at"] and a["date"] >= date_cls.today().isoformat()):
            await ask_person(a["id"])
        else:
            db.forget_deferred_question(item["assignment_id"])
    async with _poll_lock:
        for poll in db.unsent_polls(date_cls.today().isoformat()):
            if not sending_allowed():
                return
            await send_poll(poll["id"])


def _schedule_snapshot(schedule_id: int) -> dict:
    sched = db.get_schedule_by_id(schedule_id)
    participants = [
        {"person_id": a["person_id"], "role": a["role"], "kind": a["kind"], "slot": a["slot"]}
        for a in db.assignments_of(schedule_id)
        if a["person_id"] and a["status"] in {"pending", "confirmed"}
    ]
    return {
        "participants": participants,
        "description": sched["description"],
        "service_start": db.service_start_for(sched["team_id"], sched["date"]),
    }


def _participant_title(team_id: int, entry: dict) -> str:
    kind = "стажёр" if entry["kind"] == "trainee" else "ответственный"
    return f"{scheduler.role_display(team_id, entry['role'])} ({kind})"


async def _notify_role_trainee_change(sched, entry: dict, added: bool):
    if entry["kind"] != "trainee":
        return
    action = "добавлен" if added else "снят"
    text = (
        f"Стажёр {_person_display(entry['person_id'])} {action} "
        f"в роли {scheduler.role_display(sched['team_id'], entry['role'])} "
        f"на {scheduler.human_date(sched['date'])}."
    )
    rows = [
        a for a in db.assignments_of(sched["id"])
        if a["role"] == entry["role"] and a["kind"] == "responsible"
        and a["person_id"] and a["person_id"] != entry["person_id"]
        and a["status"] in {"pending", "confirmed"}
    ]
    if rows:
        for a in rows:
            await _notify_person(a["person_id"], text)
    else:
        await notify_team(sched["team_id"], text, role=entry["role"])


async def _notify_initial_participants(sched, snapshot: dict):
    for entry in snapshot["participants"]:
        title = _participant_title(sched["team_id"], entry)
        await _notify_person(
            entry["person_id"],
            f"Ты включён в расписание на {scheduler.human_date(sched['date'])}: {title}.",
        )


def _entry_key(entry: dict) -> tuple:
    return (entry["person_id"], entry["role"], entry["kind"])


async def _notify_schedule_diff(sched, old: dict, new: dict):
    previous = {_entry_key(p): p for p in old.get("participants", [])}
    current = {_entry_key(p): p for p in new["participants"]}
    prev_by_person = {p["person_id"]: p for p in old.get("participants", [])}
    curr_by_person = {p["person_id"]: p for p in new["participants"]}
    human = scheduler.human_date(sched["date"])
    for key, entry in previous.items():
        if key not in current:
            await _notify_person(
                entry["person_id"],
                f"Тебя сняли с расписания на {human}: {_participant_title(sched['team_id'], entry)}.",
            )
            await _notify_role_trainee_change(sched, entry, added=False)
    for key, entry in current.items():
        before = prev_by_person.get(entry["person_id"])
        if before is None:
            await _notify_person(
                entry["person_id"],
                f"Ты включён в расписание на {human}: {_participant_title(sched['team_id'], entry)}.",
            )
            await _notify_role_trainee_change(sched, entry, added=True)
        elif key not in previous or ("slot" in before and before["slot"] != entry["slot"]):
            await _notify_person(
                entry["person_id"],
                f"Тебя перевели на {human}: {_participant_title(sched['team_id'], entry)}.",
            )
    if (old.get("description") != new.get("description")
            or old.get("service_start") != new.get("service_start")):
        for person_id in curr_by_person:
            await _notify_person(
                person_id, f"Расписание на {human} обновлено. Проверь актуальную версию."
            )


_publish_lock = asyncio.Lock()


async def publish_schedule(schedule_id: int, notify_missing: bool = True) -> bool:
    """Единая публикация для ручной кнопки и автопилота.

    Незакрытые роли ответственных закрываются автоматически; таким людям
    уходит отдельное уведомление об автоназначении.
    """
    async with _publish_lock:
        return await _publish_schedule(schedule_id, notify_missing)


async def _publish_schedule(schedule_id: int, notify_missing: bool) -> bool:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return False
    if sched["status"] == "published":
        return await _sync_published_schedule(schedule_id)
    unconfirmed = {
        a["id"] for a in db.assignments_of(schedule_id)
        if a["kind"] == "responsible" and a["status"] != "confirmed"
    }
    missing = scheduler.auto_assign_responsible(schedule_id)
    if missing:
        if notify_missing and not sched["publish_notice_sent"]:
            await notify_team(
                sched["team_id"],
                f"⚠️ Не могу опубликовать расписание на {scheduler.human_date(sched['date'])}: "
                f"не закрыты роли {', '.join(scheduler.role_display(sched['team_id'], r) for r in missing)}. "
                "Назначь человека вручную.",
                markup=kb.open_schedule(sched["team_id"], sched["date"]),
            )
            db.set_publish_notice_sent(schedule_id, True)
        return False
    if sched["publish_notice_sent"]:
        db.set_publish_notice_sent(schedule_id, False)

    await notify_auto_assigned(schedule_id, unconfirmed)
    sched = db.get_schedule_by_id(schedule_id)
    text = scheduler.render(schedule_id, draft=False)
    chat = db.get_setting(sched["team_id"], "publish_chat")
    message_id = None
    if chat:
        msg = await bot.send_message(
            chat, text, parse_mode=None, **publish_kwargs(sched["team_id"])
        )
        message_id = msg.message_id
    snapshot = _schedule_snapshot(schedule_id)
    db.save_publication(schedule_id, chat, message_id, json.dumps(snapshot, ensure_ascii=False))
    if not sched["published_snapshot"]:
        await _notify_initial_participants(sched, snapshot)
    await _ask_ready_trainees(schedule_id)
    return True


async def notify_auto_assigned(schedule_id: int, unconfirmed: set[int]):
    for a in db.assignments_of(schedule_id):
        if a["id"] in unconfirmed and a["status"] == "confirmed":
            await _notify_person(
                a["person_id"],
                f"Ты автоматически назначен ответственным за "
                f"{scheduler.role_display(a['team_id'], a['role'])} на {scheduler.human_date(a['date'])}, "
                "так как не успел ответить.",
            )


async def sync_published_schedule(schedule_id: int) -> bool:
    async with _publish_lock:
        return await _sync_published_schedule(schedule_id)


async def _sync_published_schedule(schedule_id: int) -> bool:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or sched["status"] != "published":
        return False
    old = json.loads(sched["published_snapshot"]) if sched["published_snapshot"] else {}
    new = _schedule_snapshot(schedule_id)
    if new == old and sched["published_message_id"]:
        return True
    text = scheduler.render(schedule_id, draft=False)
    chat = sched["published_chat_id"] or db.get_setting(sched["team_id"], "publish_chat")
    message_id = sched["published_message_id"]
    if chat and message_id:
        try:
            await bot.edit_message_text(
                text, chat_id=chat, message_id=message_id, parse_mode=None
            )
        except TelegramBadRequest as e:
            error = str(e).lower()
            if "message is not modified" in error:
                pass
            elif "not found" in error or "message_id_invalid" in error:
                # Пост удалили в канале: отправляем заново и обновляем message_id.
                log.warning("пост расписания %s недоступен для правки (%s), отправляю новый", schedule_id, e)
                msg = await bot.send_message(
                    chat, text, parse_mode=None, **publish_kwargs(sched["team_id"])
                )
                message_id = msg.message_id
            else:
                log.warning("не смог отредактировать расписание %s: %s", schedule_id, e)
                return False
        except Exception as e:
            # Не плодим новые посты в чате из-за временного сбоя: следующий
            # ответ или изменение повторит правку существующего сообщения.
            log.warning("не смог отредактировать расписание %s: %s", schedule_id, e)
            return False
    elif chat:
        msg = await bot.send_message(
            chat, text, parse_mode=None, **publish_kwargs(sched["team_id"])
        )
        message_id = msg.message_id
    db.save_publication(schedule_id, chat, message_id, json.dumps(new, ensure_ascii=False))
    await _notify_schedule_diff(sched, old, new)
    await _ask_ready_trainees(schedule_id)
    return True


async def _handle_cant_serve(message: Message):
    person = db.get_person_by_tg_id(message.from_user.id)
    if not person:
        await message.answer("Не нашёл тебя в списке команды.")
        return
    today = date_cls.today().isoformat()

    polls = db.upcoming_polls_for_person(person["id"], today)
    if polls:
        poll = polls[0]
        sched = db.get_schedule_by_id(poll["schedule_id"])
        db.set_poll_status(poll["id"], "no")
        db.add_decline(poll["schedule_id"], poll["person_id"], poll["role"])
        db.add_signal("decline", poll["person_id"], poll["role"], poll["date"])
        if sched:
            for a in db.assignments_of(sched["id"]):
                if (a["role"] == poll["role"] and a["kind"] == poll["kind"]
                        and a["person_id"] == person["id"] and a["status"] == "pending"):
                    db.put_assignment(
                        sched["id"], a["role"], a["slot"], None, "vacant", kind=a["kind"],
                    )
        await _delete_poll_messages(poll)
        role = db.role_by_key(poll["team_id"], poll["role"])
        title = role.title if role else poll["role"]
        human = scheduler.human_date(poll["date"])
        await message.answer(f"Понял, {human} тебя не ставим на «{title}».")
        await notify_team(
            poll["team_id"],
            f"❌ {esc(poll['name'])} отметил, что не может «{title}» на {human}.",
            role=poll["role"],
        )
        if sched and not db.pending_polls_for_role(sched["id"], poll["role"], poll["kind"]):
            for a in db.assignments_of(sched["id"]):
                if (a["role"] == poll["role"] and a["kind"] == poll["kind"]
                        and a["status"] == "vacant"):
                    await ask_next_replacement(sched["id"], poll["role"], a["slot"], poll["kind"])
        elif sched:
            await sync_published_schedule(sched["id"])
        return

    pending = [
        x for x in db.upcoming_assignments_for_tg(message.from_user.id, today)
        if x["status"] == "pending"
    ]
    if not pending:
        await message.answer("Сейчас у тебя нет служений, которые ждут ответа.")
        return
    a = db.get_assignment(pending[0]["id"])
    if not a:
        await message.answer("Служение уже изменилось — попробуй ещё раз.")
        return
    reply = await _decline_assignment(a)
    await message.answer(reply)
    await ask_next_replacement(a["schedule_id"], a["role"], a["slot"], a["kind"])


@router.message(F.chat.type == "private", F.text == CANT_SERVE)
async def on_cant_serve(message: Message):
    async with answer_lock:
        await _handle_cant_serve(message)
