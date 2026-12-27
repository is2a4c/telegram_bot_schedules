"""Назначения, подтверждения, предложения, замены, публикация и синхронизация постов.

Инвариант UX: ответ на callback уходит сразу после короткой транзакции в БД,
до любых сетевых рассылок и правки постов. Под локом answer_lock — только
синхронные вызовы SQLite без await на сеть. Посты расписания обновляются строго
редактированием уже существующих сообщений во всех зарегистрированных источниках.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
import keyboards as kb
import max_post
import scheduler
from access import can_manage_role, esc, safe_edit
from app import CANT_SERVE, PERSON_KEYBOARD, bot
from config import (
    ADMINS, ASSIGNMENT_SILENCE_HOURS, MAX_API_URL, MAX_BOT_TOKEN, MAX_CA_FILE,
    REMIND_AFTER_HOURS, REMIND_MAX,
)
from notifications import local_now, sending_allowed, today_iso
from notifier import (
    _notify_person, _person_display, notify_team, publish_kwargs, send_with_retry,
)

log = logging.getLogger("media_bot")
router = Router()

_question_lock = asyncio.Lock()
_reminder_lock = asyncio.Lock()
answer_lock = asyncio.Lock()
_poll_lock = asyncio.Lock()
_send_poll_lock = asyncio.Lock()
_publish_lock = asyncio.Lock()
_replacement_lock = asyncio.Lock()

_POSITIVE_WORDS = {
    "да", "+", "подтверждаю", "смогу", "ок", "ok", "хорошо", "могу", "подтверждаю✅", "👍", "✅",
}




def _role_title(team_id: int, role_key: str) -> str:
    role = db.role_by_key(team_id, role_key)
    return role.title if role else role_key


def _question_title(a) -> str:
    return _role_title(a["team_id"], a["role"])




async def _cb_answer(cb: CallbackQuery, text: Optional[str] = None, show_alert: bool = False):
    try:
        await cb.answer(text, show_alert=show_alert) if text is not None else await cb.answer()
    except Exception as e:
        log.debug("не удалось ответить на callback: %s", e)


async def _safe_edit_message(message, text: str, reply_markup=None) -> bool:
    if message is None or not hasattr(message, "edit_text"):
        return False
    try:
        await message.edit_text(text, reply_markup=reply_markup)
        return True
    except TelegramBadRequest as e:
        low = str(e).lower()
        if "not modified" in low:
            return True
        log.warning("не смог отредактировать сообщение ответа: %s", e)
        if not any(part in low for part in ("not found", "can't be edited", "message to edit")):
            return False
    except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as e:
        # Таймаут не доказывает, что правка не применилась: новое сообщение было бы дублем.
        log.warning("сбой сети при редактировании сообщения ответа: %s", e)
        return False
    except Exception as e:
        log.warning("сбой при редактировании сообщения ответа: %s", e)
        return False
    chat_id = getattr(getattr(message, "chat", None), "id", None) or getattr(message, "_chat_id", None)
    if chat_id is None:
        return False
    try:
        await send_with_retry(chat_id, text, reply_markup=reply_markup)
        return True
    except Exception as e:
        log.warning("не смог отправить резервное подтверждение в чат %s: %s", chat_id, e)
        return False


async def _safe_edit_dm(tg_id: Optional[int], message_id: Optional[int], text: Optional[str] = None,
                       reply_markup=None) -> bool:
    if not tg_id or not message_id:
        return False
    try:
        if text is not None:
            await bot.edit_message_text(text, chat_id=tg_id, message_id=message_id, reply_markup=reply_markup)
        else:
            await bot.edit_message_reply_markup(chat_id=tg_id, message_id=message_id, reply_markup=reply_markup)
        return True
    except Exception as e:
        log.debug("не смог обновить ЛС сообщение %s/%s: %s", tg_id, message_id, e)
        return False


def _cancel_only_markup(assignment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Не смогу — снять меня", callback_data=f"ans:{assignment_id}:no"),
    ]])


def published_schedule_markup(schedule_id: int) -> Optional[InlineKeyboardMarkup]:
    sched = db.get_schedule_by_id(schedule_id)
    if sched and scheduler.service_started(sched["team_id"], sched["date"]):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🙋 Могу участвовать", callback_data=f"pub:join:{schedule_id}"),
    ]])


def _max_schedule_buttons(schedule_id: int) -> list:
    sched = db.get_schedule_by_id(schedule_id)
    if sched and scheduler.service_started(sched["team_id"], sched["date"]):
        return []
    return [[
        {"type": "callback", "text": "🙋 Могу участвовать", "payload": f"pub:join:{schedule_id}"},
    ]]


async def ensure_person_keyboard(person_id: int, tg_id: int):
    """Один раз показать человеку кнопку «Не смогу» (если нужен reply-режим)."""
    if not tg_id or db.keyboard_sent(person_id):
        return
    try:
        await bot.send_message(
            tg_id,
            "Когда расписание выйдет — ответить можно кнопками под постом или здесь. "
            "Если не сможешь служить — нажми «Не смогу».",
            reply_markup=PERSON_KEYBOARD,
        )
        db.mark_keyboard_sent(person_id)
    except Exception as e:
        log.warning("не смог отправить reply-клавиатуру %s: %s", person_id, e)


def _needs_responsible_backup(schedule_id: int, person_id: int) -> bool:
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
    sent = 0
    for a in db.assignments_of(schedule_id):
        if (a["kind"] == "trainee" and a["status"] == "pending"
                and a["person_id"] and not a["asked_at"]):
            if await ask_person(a["id"]):
                sent += 1
            await asyncio.sleep(0.05)
    return sent


def _warn_curator_once(key: str, team_id: int, text: str, role: Optional[str] = None) -> bool:
    """Вернуть True, если куратору ещё не слали именно это предупреждение по ключу."""
    if db.get_app_setting(key):
        return False
    db.set_app_setting(key, "1")
    asyncio.ensure_future(_notify_team_safe(team_id, text, role))
    return True


async def _notify_team_safe(team_id: int, text: str, role: Optional[str] = None):
    try:
        await notify_team(team_id, text, role=role)
    except Exception as e:
        log.warning("не смог уведомить кураторов команды %s: %s", team_id, e)


async def _ask_person(assignment_id: int) -> bool:
    a = db.get_assignment(assignment_id)
    if (not a or not a["person_id"] or a["status"] != "pending"
            or a["asked_at"] or scheduler.service_started(a["team_id"], a["date"])):
        return False
    role_obj = db.role_by_key(a["team_id"], a["role"])
    is_combine = bool(role_obj and role_obj.combine)
    if (a["kind"] == "trainee" and not a["reserved"] and not is_combine
            and _needs_responsible_backup(a["schedule_id"], a["person_id"])):
        return False
    if not sending_allowed():
        db.defer_question(assignment_id, a["person_id"])
        return False

    existing_poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"])
    if existing_poll and existing_poll["status"] == "pending":
        if existing_poll["message_id"]:
            marked = db.mark_asked(
                assignment_id, local_now().isoformat(timespec="seconds"),
                existing_poll["message_id"], expected_person_id=a["person_id"],
            )
            if marked:
                db.forget_deferred_question(assignment_id)
            return marked
        if await send_poll(existing_poll["id"]):
            poll_now = db.get_poll(existing_poll["id"])
            marked = db.mark_asked(
                assignment_id, local_now().isoformat(timespec="seconds"),
                poll_now["message_id"], expected_person_id=a["person_id"],
            )
            if marked:
                db.forget_deferred_question(assignment_id)
            return marked

    db.forget_deferred_question(assignment_id)
    now_iso = local_now().isoformat(timespec="seconds")
    if not a["tg_id"]:
        db.mark_asked(assignment_id, now_iso, expected_person_id=a["person_id"])
        _warn_curator_once(
            f"no_tg_warn:{assignment_id}:{a['person_id']}",
            a["team_id"],
            f"ℹ️ {esc(a['name'])} добавлен(а) в расписание на «{esc(_question_title(a))}» "
            f"({scheduler.human_date(a['date'])}), "
            "но Telegram у бота для него не привязан — в личку написать не могу. "
            "Откликнуться можно кнопкой «🙋 Могу участвовать» прямо под постом расписания.",
            role=a["role"],
        )
        return False

    text = _invitation_text(a["team_id"], a["role"], a["kind"], a["date"], a["person_id"])
    try:
        msg = await send_with_retry(a["tg_id"], text, reply_markup=kb.ask_keyboard(assignment_id))
    except TelegramForbiddenError:
        log.warning("бот заблокирован пользователем %s (%s)", a["name"], a["tg_id"])
        db.mark_asked(assignment_id, now_iso, expected_person_id=a["person_id"])
        _warn_curator_once(
            f"blocked_dm:{assignment_id}:{a['person_id']}",
            a["team_id"],
            f"⚠️ {esc(a['name'])} закрыл(а) бота в личке — вопрос в личку не дошёл. "
            "Можно ответить кнопкой под постом расписания в чате.",
            role=a["role"],
        )
        return False
    except Exception as e:
        log.warning("не отправил вопрос %s (временная ошибка, повторим): %s", a["name"], e)
        db.defer_question(assignment_id, a["person_id"])
        return False
    message_id = msg.message_id if isinstance(msg.message_id, int) else None
    if not db.mark_asked(assignment_id, now_iso, message_id, expected_person_id=a["person_id"]):
        await _safe_edit_dm(a["tg_id"], message_id, "Вопрос уже неактуален.", None)
        return False
    db.forget_deferred_question(assignment_id)
    return True




async def ask_person(assignment_id: int) -> bool:
    async with _question_lock:
        return await _ask_person(assignment_id)


def _invitation_text(team_id: int, role_key: str, kind: str, iso_date: str, person_id: int) -> str:
    human = scheduler.human_date(iso_date)
    role = db.role_by_key(team_id, role_key)
    title = role.title if role else role_key
    if role and role.combine:
        return f"Приглашаю на «{esc(title)}» {human} — дополнительная роль, совместимая с другими. Сможешь?"
    if kind == "trainee":
        text = f"Ты назначен стажёром на «{esc(title)}» ({human}). Подтверди участие, если сможешь."
    else:
        text = f"Ты назначен ответственным за {esc(title.lower())} на {human}. Подтверди участие, если сможешь."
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
        return bool(
            target and target["role"] == poll["role"] and target["kind"] == poll["kind"]
            and target["status"] in {"pending", "vacant"}
        )
    if poll["kind"] == "responsible":
        return bool(scheduler.open_slots(poll["schedule_id"], poll["role"]))
    return any(
        a["role"] == poll["role"] and a["kind"] == "trainee" and a["status"] == "pending"
        for a in db.assignments_of(poll["schedule_id"])
    )




async def _send_poll_inner(poll_id: int) -> bool:
    poll = db.get_poll(poll_id)
    if not poll or poll["status"] != "pending" or poll["message_id"]:
        return False
    if scheduler.service_started(poll["team_id"], poll["date"]):
        db.set_poll_status(poll_id, "closed")
        return False
    if not sending_allowed():
        return False
    if not _poll_target_open(poll):
        db.set_poll_status(poll_id, "closed")
        return False
    title = _question_title(poll)
    human = scheduler.human_date(poll["date"])
    if not poll["tg_id"]:
        db.set_poll_status(poll_id, "closed")
        _warn_curator_once(
            f"poll_no_tg:{poll_id}",
            poll["team_id"],
            f"⚠️ {esc(poll['name'])} без привязанного Telegram — предложение «{esc(title)}» на {human} "
            "не ушло в личку. Пусть откликнется кнопкой под постом расписания.",
        )
        return False
    text = _invitation_text(poll["team_id"], poll["role"], poll["kind"], poll["date"], poll["person_id"])
    try:
        msg = await send_with_retry(poll["tg_id"], text, reply_markup=poll_keyboard(poll_id))
    except TelegramForbiddenError:
        db.set_poll_status(poll_id, "closed")
        log.warning("кандидат %s закрыл бота — опрос %s закрыт", poll["name"], poll_id)
        _warn_curator_once(
            f"poll_blocked:{poll_id}",
            poll["team_id"],
            f"⚠️ {esc(poll['name'])} закрыл(а) бота в личке — предложение «{esc(title)}» в личку не ушло. "
            "Можно откликнуться кнопкой под постом расписания в общем чате.",
        )
        return False
    except Exception as e:
        log.warning("не отправил опрос %s (оставляю открытым для повтора): %s", poll_id, e)
        attempts = int(db.get_app_setting(f"poll_attempts:{poll_id}", "0") or "0") + 1
        db.set_app_setting(f"poll_attempts:{poll_id}", str(attempts))
        if attempts >= 12:
            db.set_poll_status(poll_id, "closed")
            log.warning("опрос %s закрыт после %s неудачных попыток доставки", poll_id, attempts)
        return False
    if not db.set_poll_message(poll_id, msg.message_id, only_pending=True):
        try:
            await bot.delete_message(poll["tg_id"], msg.message_id)
        except Exception:
            await _safe_edit_dm(poll["tg_id"], msg.message_id, "Вопрос уже неактуален.", None)
        return False
    db.set_app_setting(f"poll_attempts:{poll_id}", "0")
    return True


async def send_poll(poll_id: int) -> bool:
    async with _send_poll_lock:
        return await _send_poll_inner(poll_id)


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
        if not sched or scheduler.service_started(sched["team_id"], sched["date"]):
            return False
        role = db.role_by_key(sched["team_id"], role_key)
        if person_id in db.declined_people(schedule_id) and not (role and role.combine):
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
        for a in rows:
            if not (a["person_id"] == person_id and a["id"] != target["id"]
                    and (a["status"] == "confirmed" or a["reserved"])):
                continue
            if a["role"] == role_key:
                return False
            other_role = db.role_by_key(sched["team_id"], a["role"])
            if (role and role.combine) or (other_role and other_role.combine):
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
            await send_poll(existing["id"])
            fresh = db.get_poll(existing["id"])
            return bool(fresh and fresh["status"] == "pending")
        if existing:
            db.reopen_poll(existing["id"], target["id"])
            poll_id = existing["id"]
        else:
            poll_id = db.create_poll(
                schedule_id, role_key, person_id, kind=kind, assignment_id=target["id"],
            )
        await send_poll(poll_id)
        fresh_poll = db.get_poll(poll_id)
        return bool(fresh_poll and fresh_poll["status"] == "pending")




async def escalate_silent_assignments(
    now: Optional[datetime] = None, schedule_id: Optional[int] = None
) -> int:
    if not sending_allowed():
        return 0
    now = now or local_now()
    silent_before = (now - timedelta(hours=ASSIGNMENT_SILENCE_HOURS)).isoformat(timespec="seconds")
    rows = [
        row for row in db.pending_escalations(silent_before, today_iso(), schedule_id)
        if not scheduler.service_started(row["team_id"], row["date"])
    ]
    sent = 0
    for a in rows:
        try:
            await send_with_retry(
                a["tg_id"],
                f"Напоминаю про расписание на {scheduler.human_date(a['date'])} — «{esc(_role_title(a['team_id'], a['role']))}». "
                "Подтверди участие, если сможешь.",
                reply_markup=kb.ask_keyboard(a["id"]),
            )
        except Exception as e:
            log.warning("не отправил эскалацию %s: %s", a["id"], e)
            continue
        db.mark_escalated(a["id"], now.isoformat(timespec="seconds"))
        combine_keys = {r.key for r in db.roles_for_team(a["team_id"]) if r.combine}
        busy = {
            row["person_id"] for row in db.assignments_of(a["schedule_id"])
            if row["person_id"] and row["id"] != a["id"]
            and row["status"] in {"pending", "confirmed"} and row["role"] not in combine_keys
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
    try:
        _, assignment_id, person_id = cb.data.split(":")
        assignment_id, person_id = int(assignment_id), int(person_id)
    except (ValueError, IndexError):
        await _cb_answer(cb, "Некорректная кнопка", show_alert=True)
        return
    assignment = db.get_assignment(assignment_id)
    if not assignment or not can_manage_role(assignment["team_id"], assignment["role"], cb.from_user.id):
        await _cb_answer(cb, "Это не твоя роль", show_alert=True)
        return
    ok = await offer_candidate(
        assignment["schedule_id"], assignment["role"], assignment["kind"],
        person_id, assignment_id=assignment["id"],
    )
    poll = db.poll_for(
        assignment["schedule_id"], assignment["role"], person_id, assignment["kind"]
    )
    if ok:
        await _cb_answer(cb, "Предложил" + (" — отправлю в окно рассылки" if poll and not poll["message_id"] else ""))
    else:
        await _cb_answer(cb, "Этот человек уже не подходит (занят или слот закрыт)", show_alert=True)


def _clear_provisional(sched, person_id: int, keep_assignment_id: int) -> list:
    target = db.get_assignment(keep_assignment_id)
    target_role = db.role_by_key(sched["team_id"], target["role"]) if target else None
    if target_role and target_role.combine:
        return []
    cleared = []
    for a in db.assignments_of(sched["id"]):
        if (a["id"] != keep_assignment_id and a["person_id"] == person_id
                and a["status"] == "pending" and not a["reserved"]):
            role = db.role_by_key(sched["team_id"], a["role"])
            if role and role.combine:
                continue
            db.place_person(
                sched["id"], a["role"], a["slot"], None, "vacant", kind=a["kind"], reserved=False,
            )
            cleared.append(a)
    return cleared




def busy_conflict(sched, role_key: str, person_id: int,
                  except_id: Optional[int] = None) -> Optional[str]:
    target_role = db.role_by_key(sched["team_id"], role_key)
    if target_role and target_role.combine:
        return None
    combine_keys = {r.key for r in db.roles_for_team(sched["team_id"]) if r.combine}
    for a in db.assignments_of(sched["id"]):
        if a["role"] in combine_keys or a["person_id"] != person_id or a["id"] == except_id:
            continue
        if a["status"] != "confirmed" and not a["reserved"]:
            continue
        if a["role"] == role_key:
            return "Ты уже занят(а) в другом слоте этой даты."
        other_role = db.role_by_key(sched["team_id"], a["role"])
        if other_role and other_role.combine:
            continue
        return "Ты уже занят(а) в другом слоте этой даты."
    return None




async def _retire_poll_messages_except(poll, keep_mid=None):
    for mid in (poll.get("message_id"), poll.get("reminder_message_id")):
        if not mid or mid == keep_mid or not poll.get("tg_id"):
            continue
        if mid == poll.get("reminder_message_id") and db.poll_message_in_use(poll["id"], poll["tg_id"], mid):
            continue
        try:
            await bot.delete_message(poll["tg_id"], mid)
        except Exception:
            await _safe_edit_dm(poll["tg_id"], mid, reply_markup=None)


async def _retire_poll_messages(poll):
    """Удалить сообщения опроса; если удалить нельзя — снять клавиатуру, чтобы не было живой кнопки."""
    for mid in (poll["message_id"], poll["reminder_message_id"]):
        if not mid or not poll["tg_id"]:
            continue
        if mid == poll["reminder_message_id"] and db.poll_message_in_use(poll["id"], poll["tg_id"], mid):
            continue
        try:
            await bot.delete_message(poll["tg_id"], mid)
        except Exception as e:
            log.debug("не удалил сообщение опроса %s: %s — снимаю клавиатуру", mid, e)
            await _safe_edit_dm(poll["tg_id"], mid, reply_markup=None)


async def _close_poll(poll):
    db.set_poll_status(poll["id"], "closed")
    await _retire_poll_messages(poll)


async def close_person_poll(schedule_id: int, role_key: str, person_id: int, kind: str = "responsible"):
    poll = db.poll_for(schedule_id, role_key, person_id, kind)
    if poll and poll["status"] == "pending":
        await _close_poll(poll)


async def close_role_polls_if_staffed(schedule_id: int, role_key: str):
    if scheduler.open_slots(schedule_id, role_key):
        return
    for p in db.polls_of_schedule(schedule_id):
        if p["role"] == role_key and p["kind"] == "responsible" and p["status"] == "pending":
            await _close_poll(p)




async def _close_stale_polls(schedule_id: int):
    """Закрыть опросы, чей привязанный слот уже перешёл другому человеку или закрыт."""
    to_close = []
    for p in db.polls_of_schedule(schedule_id):
        if p["status"] != "pending":
            continue
        if not _poll_target_open(p):
            to_close.append(p)
    for p in to_close:
        await _close_poll(p)




async def ask_next_replacement(
    schedule_id: int, role_key: str, slot: int, kind: str = "responsible",
    exclude_person_id: Optional[int] = None,
) -> bool:
    async with _replacement_lock:
        return await _ask_next_replacement(schedule_id, role_key, slot, kind, exclude_person_id)


async def _ask_next_replacement(
    schedule_id: int, role_key: str, slot: int, kind: str,
    exclude_person_id: Optional[int],
) -> bool:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or scheduler.service_started(sched["team_id"], sched["date"]):
        return False
    role_obj = db.role_by_key(sched["team_id"], role_key)
    is_combine = bool(role_obj and role_obj.combine)
    title = _role_title(sched["team_id"], role_key)
    human = scheduler.human_date(sched["date"])
    slot_row = db.place_person(
        schedule_id, role_key, slot, None, "vacant", kind=kind, reserved=False, source="auto"
    )
    slot_id = slot_row["id"]
    combine_keys = {r.key for r in db.roles_for_team(sched["team_id"]) if r.combine}
    busy = {
        a["person_id"] for a in db.assignments_of(schedule_id)
        if a["person_id"] and a["status"] in {"pending", "confirmed"} and a["role"] not in combine_keys
    }
    same_role = {
        a["person_id"] for a in db.assignments_of(schedule_id)
        if a["role"] == role_key and a["kind"] == kind and a["slot"] != slot and a["person_id"]
    }
    declined = db.declined_people(schedule_id)
    if exclude_person_id is not None:
        declined |= {exclude_person_id}
    candidates = []
    if kind == "responsible":
        candidates.extend(scheduler.rank_candidates(
            sched["team_id"], role_key, sched["date"], busy if not is_combine else same_role, declined | same_role, mastery="responsible"
        ))
        if not is_combine:
            for t in scheduler.rank_candidates(
                sched["team_id"], role_key, sched["date"], busy, declined | same_role, mastery="trainee"
            ):
                if all(p["id"] != t["id"] for p in candidates):
                    candidates.append(t)
        if not candidates:
            candidates = scheduler._curator_candidates(
                sched["team_id"], role_key, sched["date"], busy, declined | same_role,
            )
    else:
        for t in scheduler.rank_candidates(
            sched["team_id"], role_key, sched["date"], busy, declined | same_role, mastery="trainee"
        ):
            if not _needs_responsible_backup(schedule_id, t["id"]):
                candidates.append(t)

    for person in candidates:
        poll = db.poll_for(schedule_id, role_key, person["id"], kind)
        if poll and poll["status"] in {"pending", "yes", "no"}:
            continue
        db.place_person(
            schedule_id, role_key, slot, person["id"], "pending",
            kind=kind, reserved=False, source="auto",
        )
        if await ask_person(slot_id):
            await notify_team(
                sched["team_id"],
                f"🔄 Ищу замену на «{esc(title)}» {human}: спрашиваю {esc(person['name'])}.",
                role=role_key,
            )
            await sync_published_schedule(schedule_id)
            await sync_service_sheet(schedule_id)
            return True
        if any(q["assignment_id"] == slot_id for q in db.deferred_questions()):
            await sync_published_schedule(schedule_id)
            await sync_service_sheet(schedule_id)
            return False
        db.vacate_assignment(slot_id)

    db.vacate_assignment(slot_id)
    await sync_published_schedule(schedule_id)
    await sync_service_sheet(schedule_id)
    await notify_team(
        sched["team_id"],
        f"🚨 На «{esc(title)}» {human} больше некого спросить автоматически. "
        "Можно поставить любого свободного человека в карточке расписания.",
        markup=kb.open_schedule(sched["team_id"], sched["date"]),
        role=role_key,
    )
    return False




def _confirm_text(a, title: Optional[str] = None) -> str:
    human = scheduler.human_date(a["date"])
    role_title = title or _question_title(a)
    return f"✅ Записал тебя: {esc(role_title)} на {human}. Спасибо!"




def _confirm_sync_db(a: dict) -> tuple[list, list, Optional[dict]]:
    """Синхронно подтвердить назначение под answer_lock (только SQLite, без сети)."""
    db.set_assignment_status(a["id"], "confirmed")
    db.add_signal("confirm", a["person_id"], a["role"], a["date"])
    sched = db.get_schedule_by_id(a["schedule_id"])
    cleared = _clear_provisional(sched, a["person_id"], a["id"]) if sched else []
    own_poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"])
    own_poll_dict = dict(own_poll) if own_poll else None
    if own_poll and own_poll["status"] == "pending":
        db.set_poll_status(own_poll["id"], "yes")

    retire = []
    for p in db.polls_of_schedule(a["schedule_id"]):
        if p["status"] != "pending":
            continue
        if own_poll and p["id"] == own_poll["id"]:
            continue
        if p["assignment_id"] == a["id"] or p["person_id"] == a["person_id"]:
            db.set_poll_status(p["id"], "closed")
            retire.append(dict(p))
    db.forget_deferred_question(a["id"])
    return cleared, retire, own_poll_dict


def _is_combine_role(team_id: int, role_key: str) -> bool:
    role = db.role_by_key(team_id, role_key)
    return bool(role and role.combine)


def _is_combine_row(a) -> bool:
    return _is_combine_role(a["team_id"], a["role"])


async def _run_confirm_tasks(assignment_id: int, cleared: list, retire_polls: list,
                             own_poll: Optional[dict], skip_message_id: Optional[int] = None):
    """Побочные действия подтверждения — выполняются уже ПОСЛЕ cb.answer()."""
    for p in retire_polls:
        await _retire_poll_messages_except(p, skip_message_id)
    if own_poll:
        await _retire_poll_messages_except(own_poll, skip_message_id)

    fresh = db.get_assignment(assignment_id)
    if not fresh:
        return
    schedule_id = fresh["schedule_id"]
    await sync_published_schedule(schedule_id)
    await sync_service_sheet(schedule_id)
    title = _question_title(fresh)
    await notify_team(
        fresh["team_id"],
        f"✅ {esc(fresh['name'])} подтвердил(а) «{esc(title)}» на {scheduler.human_date(fresh['date'])}.",
        role=fresh["role"],
    )
    if fresh["kind"] == "responsible":
        await close_role_polls_if_staffed(schedule_id, fresh["role"])
    if not _is_combine_row(fresh) and fresh["kind"] == "responsible":
        await _ask_ready_trainees(schedule_id)
    for old in cleared:
        old_title = _role_title(old["team_id"], old["role"])
        await notify_team(
            old["team_id"],
            f"↩️ {esc(fresh['name'])} подтвердил(а) другую роль — освободилось место "
            f"«{esc(old_title)}». Ищу замену.",
            role=old["role"],
        )
        await ask_next_replacement(old["schedule_id"], old["role"], old["slot"], old["kind"])


def _decline_sync_db(a: dict) -> Optional[dict]:
    """Синхронно освободить слот и записать отказ под answer_lock; вернуть poll для очистки."""
    db.vacate_assignment(a["id"])
    if a["person_id"] and a["kind"] == "responsible":
        db.add_decline(a["schedule_id"], a["person_id"], a["role"])
        db.add_signal("decline", a["person_id"], a["role"], a["date"])
    poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"], a["kind"]) if a["person_id"] else None
    poll_dict = dict(poll) if poll else None
    if poll and poll["status"] == "pending":
        db.set_poll_status(poll["id"], "no")
    db.forget_deferred_question(a["id"])
    return poll_dict


async def _run_decline_tasks(a: dict, poll: Optional[dict], skip_message_id: Optional[int] = None):
    if poll and (not skip_message_id or poll.get("message_id") != skip_message_id):
        await _retire_poll_messages(poll)
    schedule_id = a["schedule_id"]
    await sync_published_schedule(schedule_id)
    await sync_service_sheet(schedule_id)
    title = _question_title(a)
    if a["kind"] == "responsible":
        await notify_team(
            a["team_id"],
            f"🔄 {esc(a['name'])} не может на «{esc(title)}» ({scheduler.human_date(a['date'])}). Ищу замену.",
            role=a["role"],
        )
    await ask_next_replacement(
        schedule_id, a["role"], a["slot"], a["kind"],
        exclude_person_id=a["person_id"] if a["kind"] == "trainee" else None,
    )


@router.callback_query(F.data.startswith("ans:"))
async def on_answer(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) < 3 or not parts[1].isdigit():
        await _cb_answer(cb, "Некорректная кнопка", show_alert=True)
        return
    aid, verdict = int(parts[1]), parts[2]
    cb_mid = getattr(cb.message, "message_id", None)
    alert_text = None
    edit_text_value = None
    markup_value = None
    action = None
    data_pack = None

    async with answer_lock:
        a = db.get_assignment(aid)
        if not a or not a["person_id"]:
            alert_text = "Это назначение уже неактуально — состав изменился"
            markup_value = None
        elif a["tg_id"] != cb.from_user.id:
            alert_text = "Этот вопрос уже неактуален: слот передан другому. Актуальные варианты — под постом расписания."
            markup_value = None
        elif scheduler.service_started(a["team_id"], a["date"]):
            alert_text = "Служение уже началось — ответ больше не меняет состав"
            edit_text_value = alert_text
            markup_value = None
        elif verdict == "yes":
            if a["status"] == "confirmed":
                edit_text_value = _confirm_text(a)
                markup_value = _cancel_only_markup(a["id"])
                alert_text = "Ты уже записан ✅"
                action = "resync"
                data_pack = a
            elif a["status"] != "pending":
                alert_text = "Этот вопрос уже закрыт — открой актуальный пост расписания"
                markup_value = None
            else:
                person = db.get_person(a["person_id"])
                if person and not person["active"]:
                    alert_text = "Ты выключен(а) из активного ростера — уточни у куратора"
                else:
                    sched = db.get_schedule_by_id(a["schedule_id"])
                    conflict = busy_conflict(sched, a["role"], a["person_id"], except_id=a["id"]) if sched else None
                    if conflict:
                        db.vacate_assignment(a["id"])
                        alert_text = conflict
                        edit_text_value = f"⚠️ {conflict}"
                        markup_value = None
                        action = "vacated_conflict"
                        data_pack = a
                    else:
                        cleared, retire, own_poll = _confirm_sync_db(a)
                        edit_text_value = _confirm_text(a)
                        markup_value = _cancel_only_markup(a["id"])
                        alert_text = "Записал ✅"
                        action = "confirm"
                        data_pack = (a, cleared, retire, own_poll)
        else:
            if a["status"] in {"vacant", "declined"}:
                alert_text = "Ты уже не стоишь в этом слоте"
                markup_value = None
            else:
                poll = _decline_sync_db(a)
                human = scheduler.human_date(a["date"])
                base_text = getattr(cb.message, "html_text", None) or "Расписание"
                edit_text_value = f"{base_text}\n\n❌ Понял, {human} тебя не ставим."
                markup_value = None
                alert_text = "Понял, снял тебя"
                action = "decline"
                data_pack = (a, poll)

    is_success = action in {"confirm", "decline", "resync"}
    await _cb_answer(cb, alert_text, show_alert=not is_success)
    if edit_text_value is not None:
        await _safe_edit_message(cb.message, edit_text_value, markup_value)
    elif alert_text and alert_text.startswith(("Это", "Этот", "Ты уже")):
        await _safe_edit_message(cb.message, getattr(cb.message, "html_text", "Закрыто"), None)

    try:
        if action == "confirm":
            a, cleared, retire, own_poll = data_pack
            await _run_confirm_tasks(a["id"], cleared, retire, own_poll, skip_message_id=cb_mid)
        elif action == "resync":
            await sync_published_schedule(data_pack["schedule_id"])
            await sync_service_sheet(data_pack["schedule_id"])
        elif action == "decline":
            a, poll = data_pack
            await _run_decline_tasks(a, poll, skip_message_id=cb_mid)
        elif action == "vacated_conflict":
            a = data_pack
            await sync_published_schedule(a["schedule_id"])
            await sync_service_sheet(a["schedule_id"])
            if not _is_combine_row(a):
                await ask_next_replacement(a["schedule_id"], a["role"], a["slot"], a["kind"])
    except Exception:
        log.exception("ошибка в побочных действиях ответа на назначение %s", aid)


def _apply_poll_yes_db(poll: dict) -> tuple[Optional[int], list, list, Optional[str]]:
    """Синхронно применить «да» по открытому опросу под answer_lock (без сети)."""
    if scheduler.service_started(poll["team_id"], poll["date"]):
        db.set_poll_status(poll["id"], "closed")
        return None, [], [], "Служение уже началось"
    target = _pick_poll_target(poll)
    if not target:
        db.set_poll_status(poll["id"], "closed")
        return None, [], [], "Место уже заняли — опрос закрыт"
    sched = db.get_schedule_by_id(poll["schedule_id"])
    conflict = busy_conflict(sched, poll["role"], poll["person_id"], except_id=target["id"]) if sched else None
    if conflict:
        db.set_poll_status(poll["id"], "closed")
        return None, [], [], conflict
    placed = db.place_person(
        poll["schedule_id"], poll["role"], target["slot"], poll["person_id"],
        "confirmed", kind=poll["kind"],
        reserved=bool(target["reserved"]), source=target["source"] or "auto",
    )
    db.set_poll_status(poll["id"], "yes")
    db.add_signal("confirm", poll["person_id"], poll["role"], poll["date"])
    a_now = db.get_assignment(placed["id"])
    cleared = _clear_provisional(sched, poll["person_id"], a_now["id"]) if a_now and sched else []
    db.forget_deferred_question(placed["id"])
    retire = []
    for p in db.polls_of_schedule(poll["schedule_id"]):
        if p["id"] != poll["id"] and p["status"] == "pending" and (
            (target["id"] and p["assignment_id"] == target["id"]) or p["person_id"] == poll["person_id"]
        ):
            db.set_poll_status(p["id"], "closed")
            retire.append(dict(p))
    return placed["id"], cleared, retire, None


@router.callback_query(F.data.startswith("bq:"))
async def on_poll_answer(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) < 3 or not parts[1].isdigit():
        await _cb_answer(cb, "Некорректная кнопка", show_alert=True)
        return
    poll_id, verdict = int(parts[1]), parts[2]
    cb_mid = getattr(cb.message, "message_id", None)
    alert_text = None
    edit_text_value = None
    markup_value = None
    followup = None
    retire_polls: list = []

    async with answer_lock:
        poll = db.get_poll(poll_id)
        if not poll:
            alert_text = "Этот вопрос уже неактуален"
        elif poll["tg_id"] != cb.from_user.id:
            alert_text = "Этот вопрос не тебе"
        elif poll["status"] != "pending":
            if poll["status"] == "yes":
                alert_text = "Ты уже в расписании ✅"
            elif poll["status"] == "closed":
                alert_text = "Опрос уже закрыт — место занято или снято куратором"
            else:
                alert_text = "Ты уже отказался(ась) на этот вопрос"
        elif scheduler.service_started(poll["team_id"], poll["date"]):
            db.set_poll_status(poll_id, "closed")
            alert_text = "Служение уже началось"
            edit_text_value = "Служение уже началось — вопрос закрыт."
        else:
            role = db.role_by_key(poll["team_id"], poll["role"])
            person = db.get_person(poll["person_id"])
            if not role:
                db.set_poll_status(poll_id, "closed")
                alert_text = "Этой роли больше нет"
                edit_text_value = "Этой роли больше нет."
            elif not person or not person["active"]:
                db.set_poll_status(poll_id, "closed")
                alert_text = "Ты сейчас не отмечен(а) как активный(ая) в команде — уточни у куратора"
                edit_text_value = "⚠️ Ты не отмечен как активный участник команды — уточни у куратора."
            elif verdict == "yes":
                aid_new, cleared_y, retire_y, err_y = _apply_poll_yes_db(dict(poll))
                retire_polls = retire_y
                if aid_new is None:
                    alert_text = err_y
                    edit_text_value = f"⚠️ {err_y}" if err_y and not err_y.startswith("Место уже заняли") else "⚠️ Место уже занято — спасибо за отклик!"
                else:
                    a_now = db.get_assignment(aid_new)
                    edit_text_value = _confirm_text(a_now) if a_now else "✅ Записал! Спасибо!"
                    markup_value = _cancel_only_markup(aid_new)
                    alert_text = "Записал ✅"
                    followup = ("confirm", aid_new, cleared_y, dict(poll))
            else:
                db.set_poll_status(poll_id, "no")
                sched = db.get_schedule_by_id(poll["schedule_id"])
                affected = None
                if sched:
                    for a in db.assignments_of(sched["id"]):
                        if (a["role"] == poll["role"] and a["kind"] == poll["kind"]
                                and a["person_id"] == poll["person_id"] and a["status"] in {"pending", "confirmed"}):
                            affected = dict(a)
                            _decline_sync_db(a)
                            break
                if not affected and poll["kind"] == "responsible":
                    db.add_decline(poll["schedule_id"], poll["person_id"], poll["role"])
                    db.add_signal("decline", poll["person_id"], poll["role"], poll["date"])
                human = scheduler.human_date(poll["date"])
                edit_text_value = f"❌ Понял, {human} тебя не ставим."
                markup_value = None
                alert_text = "Понял, не ставлю"
                followup = ("poll_no", affected, dict(poll))

    is_success = alert_text in {"Записал ✅", "Понял, не ставлю"}
    await _cb_answer(cb, alert_text, show_alert=not is_success)
    if edit_text_value is not None:
        await _safe_edit_message(cb.message, edit_text_value, markup_value)
    elif alert_text != "Этот вопрос не тебе":
        await _safe_edit_message(cb.message, getattr(cb.message, "html_text", "Закрыто"), None)

    try:
        if followup and followup[0] == "confirm":
            _, aid, cleared, own_poll_d = followup
            await _run_confirm_tasks(aid, cleared, retire_polls, own_poll_d, skip_message_id=cb_mid)
        elif followup and followup[0] == "poll_no":
            _, affected, poll_d = followup
            sched = db.get_schedule_by_id(poll_d["schedule_id"])
            if sched:
                await sync_published_schedule(sched["id"])
                await sync_service_sheet(sched["id"])
                if poll_d["kind"] == "responsible":
                    if affected:
                        await notify_team(
                            sched["team_id"],
                            f"🔄 {esc(poll_d['name'])} не может «{esc(_role_title(poll_d['team_id'], poll_d['role']))}» "
                            f"на {scheduler.human_date(poll_d['date'])}.",
                            role=poll_d["role"],
                        )
                        if poll_d["kind"] == "responsible":
                            await ask_next_replacement(sched["id"], poll_d["role"], affected["slot"], poll_d["kind"])
                    elif not db.pending_polls_for_role(sched["id"], poll_d["role"], poll_d["kind"]):
                        for a in db.assignments_of(sched["id"]):
                            if a["role"] == poll_d["role"] and a["kind"] == poll_d["kind"] and a["status"] == "vacant":
                                await ask_next_replacement(sched["id"], poll_d["role"], a["slot"], poll_d["kind"])
                                break
    except Exception:
        log.exception("ошибка в побочных действиях ответа на опрос %s", poll_id)


def _pick_poll_target(poll):
    """Выбрать свободный слот под подтверждение опроса: целевой, если свободен, иначе другой открытый."""
    rows = db.assignments_of(poll["schedule_id"])
    if poll["assignment_id"]:
        t = db.get_assignment(poll["assignment_id"])
        if (t and t["role"] == poll["role"] and t["kind"] == poll["kind"]
                and t["status"] in {"pending", "vacant"}
                and (not t["reserved"] or t["person_id"] in (None, poll["person_id"]))):
            return dict(t)
    free = [
        a for a in rows
        if a["role"] == poll["role"] and a["kind"] == poll["kind"]
        and a["status"] == "vacant" and not a["reserved"] and a["person_id"] is None
    ]
    if free:
        free.sort(key=lambda a: a["slot"])
        return dict(free[0])
    if poll["kind"] == "trainee":
        role_key = poll["role"]
        next_slot = db.next_free_slot(poll["schedule_id"], role_key, kind="trainee")
        return {"id": None, "slot": next_slot, "reserved": 0, "source": "auto"}
    return None






# ---------- кнопки в посте расписания ----------

async def prepare_schedule_callback(
    action: str,
    schedule_id: int,
    platform: str = "tg",
    tg_id: Optional[int] = None,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
    chat_id=None,
    message_id=None,
    max_user_id: Optional[str] = None,
) -> tuple[str, Optional[dict]]:
    async with answer_lock:
        return _volunteer_db(
            action, schedule_id, platform, tg_id, username, full_name,
            max_user_id=max_user_id, chat_id=chat_id, message_id=message_id,
        )


async def run_volunteer_plan(plan: Optional[dict]) -> None:
    await _run_volunteer_plan(plan)


async def handle_schedule_callback(
    action: str,
    schedule_id: int,
    platform: str = "tg",
    tg_id: Optional[int] = None,
    username: Optional[str] = None,
    full_name: Optional[str] = None,
    chat_id=None,
    message_id=None,
    max_user_id: Optional[str] = None,
) -> str:
    """Отклик под постом расписания (для вызовов из MAX и тестов — ждёт и синхронизацию поста)."""
    reply_text, plan = await prepare_schedule_callback(
        action, schedule_id, platform=platform, tg_id=tg_id, username=username,
        full_name=full_name, chat_id=chat_id, message_id=message_id, max_user_id=max_user_id,
    )
    if plan:
        await run_volunteer_plan(plan)
    return reply_text


def _published_post_matches(sched, platform: str, chat_id, message_id) -> bool:
    posts = [p for p in db.published_posts(sched["id"]) if p["platform"] == platform]
    for p in posts:
        if str(p["chat_id"]) != str(chat_id):
            continue
        if platform == "tg":
            try:
                if int(p["message_id"]) == int(message_id):
                    return True
            except (TypeError, ValueError):
                continue
        elif str(p["message_id"]) == str(message_id):
            return True
    if platform == "tg" and sched["published_chat_id"] and sched["published_message_id"]:
        if str(sched["published_chat_id"]) == str(chat_id):
            try:
                if int(sched["published_message_id"]) == int(message_id):
                    return True
            except (TypeError, ValueError):
                pass
    # Если публикация не записала ни строки поста, сверять не с чем — полагаемся на статус.
    return not posts and not (platform == "tg" and sched["published_message_id"])


def _volunteer_db(
    action: str, schedule_id: int, platform: str, tg_id: Optional[int],
    username: Optional[str], full_name: Optional[str],
    max_user_id: Optional[str] = None,
    chat_id=None, message_id=None,
) -> tuple[str, Optional[dict]]:
    """Чистая синхронная запись отклика в SQLite (вызывается под answer_lock, без сети)."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return "Это расписание уже неактуально — открой ближайшее.", None
    team_id = sched["team_id"]
    iso = sched["date"]
    if sched["status"] != "published":
        return "Это расписание ещё не опубликовано.", None
    if scheduler.service_started(team_id, iso):
        return "Служение уже началось — кнопка больше не меняет состав.", None
    if (chat_id is not None and message_id is not None
            and chat_id != "" and message_id != ""
            and not _published_post_matches(sched, platform, chat_id, message_id)):
        return "Эта кнопка относится не к опубликованному посту расписания.", None

    person = None
    if platform == "tg":
        if tg_id is None:
            return "Не удалось определить аккаунт Telegram для отклика.", None
        p = db.get_person_by_tg_id(tg_id)
        if p and p["team_id"] != team_id:
            other_team = db.get_team(p["team_id"])
            return (
                f"Твой Telegram привязан к команде «{(other_team['name'] if other_team else '?')}». "
                "Попроси куратора этой команды добавить тебя через её ростер."
            ), None
        if p:
            person = p
        else:
            person = db.upsert_passive_person(team_id, tg_id, username, full_name)
            if person and full_name:
                db.update_identity(person["id"], full_name, username)
                person = db.get_person(person["id"])
    else:
        max_uid = (max_user_id or "").strip()
        if not max_uid:
            return "Не удалось определить аккаунт MAX для отклика.", None
        p = db.get_person_by_max_user_id(max_uid)
        if p and p["team_id"] != team_id:
            return "Этот MAX-аккаунт привязан к другой команде.", None
        if p:
            person = p
        else:
            person = db.upsert_passive_max_person(max_uid, full_name, team_id=team_id)
            if person and person["team_id"] != team_id:
                return "Этот MAX-аккаунт привязан к другой команде.", None

    if not person:
        return (
            "Не нашёл тебя в ростере команды. Попроси куратора добавить тебя с твоим @ником — "
            "после этого эта кнопка сразу поставит тебя в расписание."
        ), None
    if not person["active"]:
        return "Ты сейчас выключен(а) из активного ростера — уточни у куратора.", None

    human = scheduler.human_date(iso)
    if action == "clean":
        return _combine_join_db(sched, person, human)
    return _media_join_db(sched, person, human)


def _combine_join_db(sched, person: dict, human: str) -> tuple[str, Optional[dict]]:
    """Поддержка старых кнопок pub:clean для произвольных совмещаемых ролей."""
    team_id, schedule_id = sched["team_id"], sched["id"]
    combine_roles = [r for r in db.roles_for_team(team_id) if r.combine]
    if not combine_roles:
        return _media_join_db(sched, person, human)
    combine_keys = {r.key for r in combine_roles}
    rows = db.assignments_of(schedule_id)
    mine = [
        a for a in rows if a["person_id"] == person["id"]
        and a["role"] in combine_keys and a["status"] in {"pending", "confirmed"}
    ]
    pending = next((a for a in mine if a["status"] == "pending"), None)
    already = next((a for a in mine if a["status"] == "confirmed"), None)
    if pending is None and already is not None:
        return f"Ты уже записан(а) на «{esc(_role_title(team_id, already['role']))}» ✅", {
            "schedule_id": schedule_id, "already": True,
        }

    if pending is not None:
        target_role = next(r for r in combine_roles if r.key == pending["role"])
        slot = pending["slot"]
    else:
        target_role = None
        slot = None
        for role in combine_roles:
            free = _open_untouched_slots(schedule_id, role.key, "responsible", role.slots, rows)
            if free:
                target_role, slot = role, free[0]
                break
        if target_role is None:
            return f"Свободных мест на дополнительные роли {human} уже нет. Спасибо за отклик!", None

    placed = db.place_person(
        schedule_id, target_role.key, slot, person["id"], "confirmed",
        kind="responsible", reserved=False, source="curator",
    )
    aid = placed["id"]
    db.remove_decline(schedule_id, person["id"], target_role.key)
    db.add_signal("confirm", person["id"], target_role.key, sched["date"])
    db.forget_deferred_question(aid)
    if not placed["previous"] or not placed["previous"].get("asked_at"):
        db.mark_asked(aid, local_now().isoformat(timespec="seconds"))
    plan = {
        "schedule_id": schedule_id, "person_id": person["id"], "tg_id": person["tg_id"],
        "name": person["name"], "team_id": team_id, "human": human, "already": False,
        "title": target_role.title, "kind_note": "", "aid": aid,
        "old_dm_mid": placed["previous"].get("message_id") if placed.get("previous") else None,
        "closed_polls": placed.get("closed_polls", []),
        "curator_text": f"🙋 {esc(person['name'])} записался(ась) на «{esc(target_role.title)}» {human}.",
        "curator_role": target_role.key,
    }
    return f"✅ Записал тебя: {target_role.title} на {human}! Уже добавил в пост.", plan

def _media_join_db(sched, person: dict, human: str) -> tuple[str, Optional[dict]]:
    team_id, schedule_id, iso = sched["team_id"], sched["id"], sched["date"]
    pid = person["id"]
    rows = db.assignments_of(schedule_id)
    mine = [
        a for a in rows
        if a["person_id"] == pid and a["status"] in {"pending", "confirmed"}
    ]
    combine_keys = {r.key for r in db.roles_for_team(team_id) if r.combine}
    pending_mine = next((a for a in mine if a["status"] == "pending"), None)
    confirmed = next(
        (a for a in mine if a["status"] == "confirmed" and a["role"] not in combine_keys), None
    )
    if pending_mine:
        chosen_role, chosen_kind, chosen_slot = pending_mine["role"], pending_mine["kind"], pending_mine["slot"]
        chosen_reserved = bool(pending_mine["reserved"])
    elif confirmed:
        title = _role_title(team_id, confirmed["role"])
        kind_note = " (стажёр)" if confirmed["kind"] == "trainee" else ""
        plan = {
            "schedule_id": schedule_id, "already": True,
            "curator_text": None,
        }
        return f"Ты уже записан(а): {title}{kind_note} на {human} ✅", plan
    else:
        picked = _pick_volunteer_slot(team_id, schedule_id, iso, pid, rows)
        if not picked:
            any_confirmed = next((a for a in rows if a["person_id"] == pid and a["status"] == "confirmed"), None)
            if any_confirmed:
                return f"Ты уже записан(а): {_role_title(team_id, any_confirmed['role'])} на {human} ✅", {
                    "schedule_id": schedule_id, "already": True,
                }
            return (
                f"Сейчас все места в расписании на {human} уже заняты. Спасибо за отклик! "
                "Если кто-то отменит — можно нажать кнопку ещё раз."
            ), None
        chosen_role, chosen_kind, chosen_slot, chosen_reserved = picked

    conflict = busy_conflict(sched, chosen_role, pid, except_id=pending_mine["id"] if pending_mine else None)
    if conflict:
        return f"{conflict} Обратись к куратору, если хочешь другую роль.", None

    placed = db.place_person(
        schedule_id, chosen_role, chosen_slot, pid, "confirmed",
        kind=chosen_kind, reserved=chosen_reserved, source="curator",
    )
    aid = placed["id"]
    a_now = db.get_assignment(aid)
    if a_now:
        _clear_provisional(sched, pid, a_now["id"])
    db.add_signal("confirm", pid, chosen_role, iso)
    db.remove_decline(schedule_id, pid, chosen_role)
    db.forget_deferred_question(aid)
    if not (a_now and a_now["asked_at"]):
        db.mark_asked(aid, local_now().isoformat(timespec="seconds"))

    role_title = _role_title(team_id, chosen_role)
    kind_note = " (стажёр)" if chosen_kind == "trainee" else ""
    plan = {
        "schedule_id": schedule_id, "person_id": pid, "tg_id": person["tg_id"],
        "name": person["name"], "team_id": team_id, "human": human, "already": False,
        "aid": aid, "old_dm_mid": a_now["message_id"] if a_now else None, "closed_polls": placed.get("closed_polls", []),
        "title": role_title, "kind_note": kind_note,
        "curator_text": f"🙋 {esc(person['name'])} откликнулся(ась) и записан(а) на «{esc(role_title)}» {human}.",
        "curator_role": chosen_role,
    }
    return f"✅ Записал тебя: {role_title}{kind_note} на {human}! Уже добавил в пост.", plan




async def _run_volunteer_plan(plan: Optional[dict]):
    """Сетевые эффекты отклика — запускаются строго ПОСЛЕ ответа на callback."""
    if not plan:
        return
    try:
        for p in plan.get("closed_polls", []):
            await _retire_poll_messages(p)
        await sync_published_schedule(plan["schedule_id"])
        await sync_service_sheet(plan["schedule_id"])
        if plan.get("already"):
            return
        await _notify_person(
            plan["person_id"],
            f"✅ Записал тебя на {plan['human']}: {esc(plan['title'])}{plan['kind_note']}. Спасибо!",
            reply_markup=_cancel_only_markup(plan["aid"]),
        )
        await _notify_team_safe(plan["team_id"], plan["curator_text"], role=plan.get("curator_role"))
    except Exception:
        log.exception("ошибка в уведомлениях отклика на расписание")




def _open_untouched_slots(schedule_id: int, role_key: str, kind: str, role_slots: int, rows: list) -> list[int]:
    """Слоты, где вообще нет живого человека (vacant или строки нет) и нет брони."""
    by_slot = {
        a["slot"]: a for a in rows if a["role"] == role_key and a["kind"] == kind
    }
    out = []
    for slot in range(role_slots):
        row = by_slot.get(slot)
        if row is None:
            out.append(slot)
        elif not row["reserved"] and row["status"] == "vacant" and not row["person_id"]:
            out.append(slot)
    return out


def _pick_volunteer_slot(team_id: int, schedule_id: int, iso: str, person_id: int, rows: list):
    roles = db.roles_for_team(team_id)
    levels = {s["role"]: s["mastery"] for s in db.skills_of(person_id)}
    declined = db.declined_people(schedule_id)
    busy_main = _busy_noncombine_ids(rows)

    # 1) Свободный ответственный слот в основной роли, которую человек умеет
    for role in roles:
        if role.combine or levels.get(role.key) != "responsible":
            continue
        free = _open_untouched_slots(schedule_id, role.key, "responsible", role.slots, rows)
        if free and person_id not in busy_main and person_id not in declined:
            slot = free[0]
            cur = next((a for a in rows if a["role"] == role.key and a["kind"] == "responsible" and a["slot"] == slot), None)
            return role.key, "responsible", slot, bool(cur["reserved"]) if cur else False

    # 2) Стажёрский слот его стажёрской роли
    for role in roles:
        if role.combine or levels.get(role.key) != "trainee" or person_id in declined or person_id in busy_main:
            continue
        free_t = [
            a["slot"] for a in rows
            if a["role"] == role.key and a["kind"] == "trainee" and a["status"] == "vacant"
            and not a["reserved"] and not a["person_id"]
        ]
        if free_t:
            return role.key, "trainee", min(free_t), False

    # 3) Первый свободный слот любой основной роли — человек сам откликнулся
    for role in roles:
        if role.combine:
            continue
        free = _open_untouched_slots(schedule_id, role.key, "responsible", role.slots, rows)
        if free and person_id not in busy_main and person_id not in declined:
            slot = free[0]
            cur = next((a for a in rows if a["role"] == role.key and a["kind"] == "responsible" and a["slot"] == slot), None)
            return role.key, "responsible", slot, bool(cur["reserved"]) if cur else False

    # 4) Совмещаемая роль — дополнительно, в пределах настроенного числа мест
    for role in roles:
        if not role.combine or person_id in declined:
            continue
        if any(a["role"] == role.key and a["person_id"] == person_id for a in rows):
            continue
        free = _open_untouched_slots(schedule_id, role.key, "responsible", role.slots, rows)
        if free:
            return role.key, "responsible", free[0], False
    return None





def _busy_noncombine_ids(rows: list, except_role: Optional[str] = None) -> set[int]:
    team_id = rows[0]["team_id"] if rows else None
    combine_keys = {r.key for r in db.roles_for_team(team_id) if r.combine} if team_id else set()
    out = set()
    for a in rows:
        if not a["person_id"] or a["role"] in combine_keys or a["status"] not in {"pending", "confirmed"}:
            continue
        if except_role and a["role"] == except_role:
            continue
        out.add(a["person_id"])
    return out




@router.callback_query(F.data.startswith("pub:join:") | F.data.startswith("pub:clean:"))
async def on_post_volunteer(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) < 3 or not parts[2].isdigit():
        await _cb_answer(cb, "Некорректная кнопка", show_alert=True)
        return
    action = "join" if parts[1] == "join" else "clean"
    schedule_id = int(parts[2])
    u = cb.from_user
    message = getattr(cb, "message", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    async with answer_lock:
        reply_text, plan = _volunteer_db(
            action, schedule_id, "tg", u.id, getattr(u, "username", None), getattr(u, "first_name", None),
            chat_id=chat_id, message_id=message_id,
        )
    await _cb_answer(cb, reply_text, show_alert=False)
    await _run_volunteer_plan(plan)


# ---------- фактические итоги после начала служения ----------


def _attendance_recipients(team_id: int, role: str) -> list[int]:
    team = db.get_team(team_id)
    recipients = db.role_curators(team_id, role)
    if team and team["curator_tg_id"]:
        recipients.append(team["curator_tg_id"])
    return list(dict.fromkeys(recipients or list(ADMINS)))


def _attendance_button(row) -> InlineKeyboardButton:
    mark = {"confirmed": "✅", "pending": "⏳", "declined": "❌"}.get(row["status"], "⚠️")
    return InlineKeyboardButton(
        text=f"{mark} {row['name'] or 'Пустое место'}"[:64], callback_data=f"atd:{row['id']}",
    )


def _attendance_retry_due(key: str) -> bool:
    previous = db.get_app_setting(key)
    if previous == "1":
        return False
    if not previous:
        return True
    try:
        attempted = datetime.fromisoformat(previous)
    except ValueError:
        return True
    return local_now() - attempted >= timedelta(hours=6)


async def review_attendance(schedule_id: int) -> int:
    """После начала спросить кураторов только о неподтверждённых; участникам не пишем."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or sched["status"] != "published" or not scheduler.service_started(sched["team_id"], sched["date"]):
        return 0
    rows = db.assignments_of(schedule_id)
    pending_by_role = {}
    for row in rows:
        if row["status"] == "pending" and row["person_id"]:
            pending_by_role.setdefault(row["role"], []).append(row)
        clear_key = f"attendance_dm_cleared:{row['id']}"
        if (row["status"] == "pending" and row["message_id"] and row["tg_id"]
                and _attendance_retry_due(clear_key)):
            cleared = await _safe_edit_dm(row["tg_id"], row["message_id"], reply_markup=None)
            db.set_app_setting(clear_key, "1" if cleared else local_now().isoformat(timespec="seconds"))
    for post in db.published_posts(schedule_id):
        post_key = f"attendance_post_buttons_removed:{schedule_id}:{post['platform']}:{post['message_id']}"
        if not _attendance_retry_due(post_key):
            continue
        cleared = False
        if post["platform"] == "tg":
            try:
                await bot.edit_message_reply_markup(
                    chat_id=post["chat_id"], message_id=int(post["message_id"]), reply_markup=None,
                )
                cleared = True
            except Exception as e:
                log.debug("кнопки начавшегося расписания ещё не сняты: %s", e)
        elif post["platform"] == "max":
            try:
                await _max_client().edit_message(
                    str(post["message_id"]), scheduler.render(schedule_id)[:3900], buttons=[],
                )
                cleared = True
            except Exception as e:
                log.debug("кнопки MAX начавшегося расписания ещё не сняты: %s", e)
        db.set_app_setting(post_key, "1" if cleared else local_now().isoformat(timespec="seconds"))
    if not sending_allowed():
        return 0
    sent = 0
    for role, pending in pending_by_role.items():
        title = _role_title(sched["team_id"], role)
        text = f"<b>Итоги · {scheduler.human_date(sched['date'])} · {esc(title)}</b>\nКто действительно служил?"
        markup = InlineKeyboardMarkup(inline_keyboard=[[_attendance_button(row)] for row in pending])
        for tg_id in _attendance_recipients(sched["team_id"], role):
            key = f"attendance_prompt:{schedule_id}:{role}:{tg_id}"
            if db.get_app_setting(key):
                continue
            try:
                msg = await send_with_retry(tg_id, text, reply_markup=markup)
            except Exception as e:
                log.warning("не смог отправить итоги служения куратору %s: %s", tg_id, e)
                continue
            db.set_app_setting(key, str(msg.message_id))
            sent += 1
    return sent


def _attendance_access(cb: CallbackQuery, assignment_id: int):
    row = db.get_assignment(assignment_id)
    if not row:
        return None, "Эта запись уже удалена"
    if not can_manage_role(row["team_id"], row["role"], cb.from_user.id):
        return None, "Это не твоя роль"
    if not scheduler.service_started(row["team_id"], row["date"]):
        return None, "Итоги откроются после начала служения"
    return row, None


def _attendance_summary(row) -> tuple[str, InlineKeyboardMarkup]:
    rows = [
        a for a in db.assignments_of(row["schedule_id"])
        if a["role"] == row["role"]
    ]
    title = _role_title(row["team_id"], row["role"])
    text = f"<b>Итоги · {scheduler.human_date(row['date'])} · {esc(title)}</b>"
    buttons = [[_attendance_button(a)] for a in rows]
    buttons.append([kb.back(f"sc:{row['date']}:{row['team_id']}")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def _attendance_used_people(row) -> set[int]:
    target = db.role_by_key(row["team_id"], row["role"])
    target_combine = bool(target and target.combine)
    combine_keys = {r.key for r in db.roles_for_team(row["team_id"]) if r.combine}
    used = set()
    for a in db.assignments_of(row["schedule_id"]):
        if not a["person_id"] or a["id"] == row["id"] or a["status"] not in {"pending", "confirmed"}:
            continue
        if a["role"] == row["role"] or (not target_combine and a["role"] not in combine_keys):
            used.add(a["person_id"])
    return used


def _attendance_replacement_markup(row) -> InlineKeyboardMarkup:
    used = _attendance_used_people(row)
    people = [
        p for p in db.all_people(row["team_id"])
        if p["active"] and p["id"] not in used and p["id"] != row["person_id"]
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        *[[InlineKeyboardButton(text=p["name"][:64], callback_data=f"atp:{row['id']}:{p['id']}")] for p in people],
        [kb.back(f"atb:{row['schedule_id']}:{row['role']}")],
    ])


@router.callback_query(F.data.startswith("atd:"))
async def on_attendance_detail(cb: CallbackQuery):
    try:
        assignment_id = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    row, error = _attendance_access(cb, assignment_id)
    if error:
        await cb.answer(error, show_alert=True)
        return
    if not row["person_id"]:
        await safe_edit(cb, "Кто фактически служил на этом месте?", _attendance_replacement_markup(row))
        await cb.answer()
        return
    text = (
        f"<b>{esc(row['name'])}</b> · {esc(_role_title(row['team_id'], row['role']))}\n"
        f"{scheduler.human_date(row['date'])} · человек действительно служил?"
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Служил", callback_data=f"atm:{assignment_id}:yes"),
            InlineKeyboardButton(text="❌ Не служил", callback_data=f"atm:{assignment_id}:no"),
        ],
        [InlineKeyboardButton(text="🔁 Фактически был другой", callback_data=f"atr:{assignment_id}")],
        [kb.back(f"atb:{row['schedule_id']}:{row['role']}")],
    ])
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(F.data.startswith("atb:"))
async def on_attendance_back(cb: CallbackQuery):
    try:
        _, raw_schedule, role = cb.data.split(":", 2)
        schedule_id = int(raw_schedule)
    except (ValueError, IndexError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    rows = [a for a in db.assignments_of(schedule_id) if a["role"] == role]
    if not rows:
        await cb.answer("Служение уже удалено", show_alert=True)
        return
    row, error = _attendance_access(cb, rows[0]["id"])
    if error:
        await cb.answer(error, show_alert=True)
        return
    text, markup = _attendance_summary(row)
    await safe_edit(cb, text, markup)
    await cb.answer()


@router.callback_query(F.data.startswith("atm:"))
async def on_attendance_mark(cb: CallbackQuery):
    try:
        _, raw_id, answer = cb.data.split(":")
        assignment_id = int(raw_id)
    except (ValueError, IndexError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    row, error = _attendance_access(cb, assignment_id)
    if error:
        await cb.answer(error, show_alert=True)
        return
    if answer not in {"yes", "no"}:
        await cb.answer("Некорректный ответ", show_alert=True)
        return
    status = "confirmed" if answer == "yes" else "declined"
    db.set_assignment_status(assignment_id, status)
    if row["person_id"] is not None:
        db.add_signal("confirm" if answer == "yes" else "decline", row["person_id"], row["role"], row["date"])
        if answer == "yes":
            db.delete_signal("not_served", row["person_id"], row["role"], row["date"])
            db.remove_decline(row["schedule_id"], row["person_id"], row["role"])
        else:
            db.add_signal("not_served", row["person_id"], row["role"], row["date"])
    await cb.answer("Отмечено")
    text, markup = _attendance_summary(db.get_assignment(assignment_id))
    await safe_edit(cb, text, markup)
    await sync_published_schedule(row["schedule_id"])


@router.callback_query(F.data.startswith("atr:"))
async def on_attendance_replace(cb: CallbackQuery):
    try:
        assignment_id = int(cb.data.split(":")[1])
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    row, error = _attendance_access(cb, assignment_id)
    if error:
        await cb.answer(error, show_alert=True)
        return
    await safe_edit(cb, "Кто фактически служил?", _attendance_replacement_markup(row))
    await cb.answer()


@router.callback_query(F.data.startswith("atp:"))
async def on_attendance_person(cb: CallbackQuery):
    try:
        _, raw_id, raw_person = cb.data.split(":")
        assignment_id, person_id = int(raw_id), int(raw_person)
    except (ValueError, IndexError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    row, error = _attendance_access(cb, assignment_id)
    if error:
        await cb.answer(error, show_alert=True)
        return
    person = db.get_person(person_id)
    if not person or person["team_id"] != row["team_id"] or not person["active"]:
        await cb.answer("Этого человека нет в активном ростере", show_alert=True)
        return
    if person_id in _attendance_used_people(row):
        await cb.answer("Этот человек уже отмечен в другом месте", show_alert=True)
        return
    if row["person_id"]:
        db.add_signal("manual_remove", row["person_id"], row["role"], row["date"])
    db.add_signal("manual_add", person_id, row["role"], row["date"])
    db.place_person(
        row["schedule_id"], row["role"], row["slot"], person_id, "confirmed",
        kind=row["kind"], reserved=False, source="curator",
    )
    db.remove_decline(row["schedule_id"], person_id, row["role"])
    await cb.answer("Фактический состав обновлён")
    text, markup = _attendance_summary(db.get_assignment(assignment_id))
    await safe_edit(cb, text, markup)
    await sync_published_schedule(row["schedule_id"])


# ---------- публикация и синхронизация ВСЕХ постов на месте ----------

def _max_client():
    return max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)


def _max_channel_id() -> str:
    import config
    return (db.get_app_setting("max_channel_id") or "").strip() or str(config.MAX_CHANNEL_ID or "").strip()


async def _send_initial_tg_post(sched, chat: str, text: str) -> Optional[object]:
    try:
        return await bot.send_message(
            chat, text, parse_mode="HTML",
            reply_markup=published_schedule_markup(sched["id"]),
            **publish_kwargs(sched["team_id"]),
        )
    except Exception as e:
        log.warning("не смог отправить первичный пост расписания в чат %s: %s", chat, e)
        _warn_curator_once(
            f"publish_tg_error:{sched['id']}:{chat}:{str(e)[:120]}",
            sched["team_id"],
            f"⚠️ Не смог отправить пост расписания на {scheduler.human_date(sched['date'])} в чат {esc(chat)}: {esc(e)}. "
            "Проверь, что бот в чате и у него есть права.",
        )
        return None


async def _send_initial_max_post(sched, text: str) -> bool:
    max_chat = _max_channel_id()
    if not max_chat or not MAX_BOT_TOKEN:
        return False
    client = _max_client()
    body = {
        "text": text[:3900],
        "attachments": [{"type": "inline_keyboard", "payload": {"buttons": _max_schedule_buttons(sched["id"])}}],
    }
    try:
        payload = await client.send(max_chat, body)
        mid = max_post.message_id(payload)
        if not mid:
            log.warning("MAX не вернул mid для поста расписания %s", sched["id"])
            return False
        db.add_published_post(sched["id"], "max", str(max_chat), mid)
        db.mirror_add("max", mid, "schedule", str(sched["id"]))
        return True
    except Exception as e:
        log.warning("не смог отправить пост расписания в MAX: %s", e)
        _warn_curator_once(
            f"publish_max_error:{sched['id']}:{str(e)[:120]}",
            sched["team_id"],
            f"⚠️ Пост расписания не удалось отправить в MAX ({esc(e)}). Проверь MAX_BOT_TOKEN и права бота в MAX-канале.",
        )
        return False


async def publish_schedule(schedule_id: int, notify_missing: bool = True) -> bool:
    """Единая публикация: сначала ставит посты, потом уведомляет людей. Всегда под локом постов."""
    async with _publish_lock:
        return await _publish_schedule(schedule_id, notify_missing)


async def _publish_schedule(schedule_id: int, notify_missing: bool) -> bool:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or scheduler.service_started(sched["team_id"], sched["date"]):
        return False
    if sched["status"] == "published":
        return await _sync_published_schedule_core(schedule_id, ensure_new_destinations=True)

    before_rows = db.assignments_of(schedule_id)
    if not before_rows:
        scheduler.build_draft(sched["team_id"], sched["date"], keep_confirmed=True)
    after_rows = db.assignments_of(schedule_id)
    await ask_everyone(schedule_id)
    text = scheduler.render(schedule_id, draft=False)
    html_text = scheduler.render(schedule_id, draft=False, mentions=True)
    chat = db.get_setting(sched["team_id"], "publish_chat") or None
    max_chat = _max_channel_id() if MAX_BOT_TOKEN else ""
    if not chat and not max_chat and not db.published_posts(schedule_id):
        key = f"publish_no_destination:{schedule_id}"
        if not db.get_app_setting(key):
            db.set_app_setting(key, "1")
            await _notify_team_safe(
                sched["team_id"],
                f"Чат публикации не настроен. Расписание на {scheduler.human_date(sched['date'])}:\n\n"
                f"<pre>{esc(text)}</pre>",
            )
        return False
    message_id = None
    has_posts_before = bool(db.published_posts(schedule_id))
    if chat and not has_posts_before:
        msg = await _send_initial_tg_post(sched, chat, html_text)
        if not msg and not max_chat:
            return False
        if msg is not None:
            message_id = msg.message_id

    if not any(p["platform"] == "max" for p in db.published_posts(schedule_id)) and max_chat:
        await _send_initial_max_post(sched, text)
    if message_id is None and not db.published_posts(schedule_id):
        return False

    snapshot = _schedule_snapshot(schedule_id)
    db.save_publication(schedule_id, chat, message_id, json.dumps(snapshot, ensure_ascii=False))
    await _clear_removed_dm_questions(before_rows, after_rows)
    await _close_stale_polls(schedule_id)
    db.update_published_snapshot(schedule_id, json.dumps(_schedule_snapshot(schedule_id), ensure_ascii=False))
    try:
        await _ask_ready_trainees(schedule_id)
    except Exception as e:
        log.warning("не смог спросить стажёров после публикации: %s", e)
    return True


async def notify_auto_assigned(schedule_id: int, unconfirmed: set[int]):
    """Уведомление об автоназначении (совместимая функция)."""
    for a in db.assignments_of(schedule_id):
        if a["id"] in unconfirmed and a["status"] == "confirmed":
            role_obj = db.role_by_key(a["team_id"], a["role"])
            label = _role_title(a["team_id"], a["role"]) if (role_obj and role_obj.combine) else f"{scheduler.role_display(a['team_id'], a['role'])}"
            await _notify_person(
                a["person_id"],
                f"Ты автоматически назначен(а) на «{esc(label)}» на {scheduler.human_date(a['date'])}, "
                "так как не успел(а) ответить. Если не сможешь — отмени кнопкой ниже.",
                reply_markup=_cancel_only_markup(a["id"]),
            )




async def sync_published_schedule(schedule_id: int) -> bool:
    async with _publish_lock:
        ok, sched, old, new = await _sync_published_schedule_core_return(schedule_id)
    if (ok and sched and old is not None and new is not None and old != new
            and not scheduler.service_started(sched["team_id"], sched["date"])):
        try:
            await _notify_schedule_diff(sched, old, new)
        except Exception as e:
            log.warning("не смог отправить дифф-уведомления: %s", e)
    await _close_stale_polls(schedule_id)
    try:
        await _ask_ready_trainees(schedule_id)
    except Exception as e:
        log.warning("не смог спросить стажёров при синхронизации: %s", e)
    return ok


async def _sync_published_schedule_core(schedule_id: int, ensure_new_destinations: bool = False) -> bool:
    ok, sched, old, new = await _sync_published_schedule_core_return(schedule_id, ensure_new_destinations)
    if (ok and sched and old is not None and new is not None and old != new
            and not scheduler.service_started(sched["team_id"], sched["date"])):
        try:
            await _notify_schedule_diff(sched, old, new)
        except Exception as e:
            log.warning("не смог отправить дифф-уведомления: %s", e)
    return ok


async def _sync_published_schedule_core_return(schedule_id: int, ensure_new_destinations: bool = False) -> tuple:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or sched["status"] != "published":
        return False, None, None, None

    old = json.loads(sched["published_snapshot"]) if sched["published_snapshot"] else {}
    new = _schedule_snapshot(schedule_id)
    text = new.get("rendered_text") or scheduler.render(schedule_id, draft=False)
    html_text = new.get("rendered_html") or scheduler.render(schedule_id, draft=False, mentions=True)
    posts = db.published_posts(schedule_id)
    primary_chat = sched["published_chat_id"] or db.get_setting(sched["team_id"], "publish_chat")
    existing_tg_chats = {p["chat_id"] for p in posts if p["platform"] == "tg"}

    changed = new != old
    all_ok = True
    for post in posts:
        fail_key = f"edit_fail_notified:{sched['id']}:{post['platform']}:{post['message_id']}"
        needs_retry = bool(db.get_app_setting(fail_key))
        if not changed and not needs_retry:
            continue
        if post["platform"] == "tg":
            ok = await _edit_tg_post(sched, post, html_text)
        elif post["platform"] == "max":
            ok = await _edit_max_post(sched, post, text)
        else:
            ok = True
        all_ok = all_ok and ok

    if primary_chat and str(primary_chat) not in existing_tg_chats:
        msg = await _send_initial_tg_post(sched, primary_chat, html_text)
        if msg is not None:
            db.add_published_post(schedule_id, "tg", str(primary_chat), str(msg.message_id))
            if not sched["published_message_id"]:
                db.save_publication(schedule_id, str(primary_chat), msg.message_id, sched["published_snapshot"] or "{}")

    max_chat = _max_channel_id()
    has_max = any(p["platform"] == "max" for p in db.published_posts(schedule_id))
    if (ensure_new_destinations or not posts) and max_chat and not has_max and MAX_BOT_TOKEN:
        await _send_initial_max_post(sched, text)

    db.update_published_snapshot(schedule_id, json.dumps(new, ensure_ascii=False))
    return all_ok, sched, old, new


async def _edit_tg_post(sched, post, text: str) -> bool:
    fail_key = f"edit_fail_notified:{sched['id']}:tg:{post['message_id']}"
    try:
        await bot.edit_message_text(
            text, chat_id=post["chat_id"], message_id=int(post["message_id"]),
            parse_mode="HTML", reply_markup=published_schedule_markup(sched["id"]),
        )
        db.set_app_setting(fail_key, "")
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            db.set_app_setting(fail_key, "")
            return True
        reason = str(e)
    except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as e:
        log.warning("сетевой сбой при правке поста расписания %s (повторится): %s", sched["id"], e)
        db.set_app_setting(fail_key, str(e)[:120])
        return False
    except Exception as e:
        reason = str(e)

    log.warning("не смог отредактировать пост расписания %s (%s): %s — новый НЕ создаю", sched["id"], post["message_id"], reason)
    if db.get_app_setting(fail_key) != reason[:120]:
        db.set_app_setting(fail_key, reason[:120])
        try:
            await notify_team(
                sched["team_id"],
                f"⚠️ Пост расписания на {scheduler.human_date(sched['date'])} недоступен для правки "
                f"({reason[:140]}). Я не создаю дубль — проверь, не удалён ли пост и права бота.",
                markup=kb.open_schedule(sched["team_id"], sched["date"]),
            )
        except Exception as e:
            log.warning("не смог сообщить куратору о проблеме правки поста: %s", e)
    else:
        db.set_app_setting(fail_key, reason[:120])
    return False


async def _edit_max_post(sched, post, text: str) -> bool:
    fail_key = f"edit_fail_notified:{sched['id']}:max:{post['message_id']}"
    try:
        client = _max_client()
        await client.edit_message(str(post["message_id"]), text[:3900], buttons=_max_schedule_buttons(sched["id"]))
        db.set_app_setting(fail_key, "")
        return True
    except Exception as e:
        reason = str(e)
        log.warning("не смог отредактировать MAX пост расписания %s: %s", sched["id"], reason)
        if db.get_app_setting(fail_key) != reason[:120]:
            db.set_app_setting(fail_key, reason[:120])
            try:
                await notify_team(
                    sched["team_id"],
                    f"⚠️ Пост расписания в MAX не обновился ({reason[:120]}). Новый не создаю — проверь права бота в канале MAX.",
                )
            except Exception:
                pass
        else:
            db.set_app_setting(fail_key, reason[:120])
        return False


async def sync_service_sheet(schedule_id: int) -> bool:
    """Обновить открытый лист служения на месте (тем же сообщением)."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or not sched["sheet_message_id"] or not sched["sheet_chat_id"]:
        return False
    text = scheduler.service_sheet_text(schedule_id)
    try:
        await bot.edit_message_text(
            f"<pre>{esc(text)}</pre>", chat_id=sched["sheet_chat_id"],
            message_id=sched["sheet_message_id"], parse_mode="HTML",
            reply_markup=kb.sheet_markup(sched["team_id"], sched["date"], schedule_id),
        )
        return True
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return True
        log.warning("лист служения %s не удалось отредактировать: %s", schedule_id, e)
        return False
    except Exception as e:
        log.warning("сбой обновления листа служения %s: %s", schedule_id, e)
        return False


async def _clear_removed_dm_questions(before_rows: list, after_rows: list):
    after_by_id = {a["id"]: a for a in after_rows}
    for old in before_rows:
        if not old["person_id"] or not old["message_id"] or not old["tg_id"]:
            continue
        now = after_by_id.get(old["id"])
        if now and now["person_id"] == old["person_id"]:
            continue
        await _safe_edit_dm(old["tg_id"], old["message_id"], reply_markup=None)


# ---------- напоминания, эскалация, отложенные вопросы ----------

async def _send_reminder_batch(rows, callback_prefix: str):
    lines = [f"{esc(rows[0]['name'])}, напоминаю про расписание 🙏", ""]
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
        msg = await send_with_retry(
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
    alive = [
        p for p in rows
        if not scheduler.service_started(p["team_id"], p["date"]) and _poll_target_open(p)
    ]
    for p in rows:
        if p not in alive:
            db.set_poll_status(p["id"], "closed")
            await _retire_poll_messages(p)
    if not alive:
        return False
    msg = await _send_reminder_batch(alive, "bq")
    if msg is None:
        return False
    now = local_now().isoformat(timespec="seconds")
    for p in alive:
        db.mark_poll_reminded(p["id"], now, msg.message_id)
    return True


async def run_reminders(schedule_id: Optional[int] = None) -> int:
    async with _reminder_lock:
        if not sending_allowed():
            return 0
        now = local_now()
        silent_before = (now - timedelta(hours=REMIND_AFTER_HOURS)).isoformat(timespec="seconds")
        today = today_iso()
        rows = db.pending_reminders(
            now.isoformat(timespec="seconds"), silent_before, today, REMIND_MAX,
        )
        if schedule_id is not None:
            rows = [r for r in rows if r["schedule_id"] == schedule_id]
        polled = db.pending_poll_keys()
        rows = [
            r for r in rows
            if (r["schedule_id"], r["role"], r["kind"], r["person_id"]) not in polled
            and not scheduler.service_started(r["team_id"], r["date"])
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
        poll_rows = [r for r in poll_rows if not scheduler.service_started(r["team_id"], r["date"])]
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
                and not a["asked_at"] and not scheduler.service_started(a["team_id"], a["date"])):
            await ask_person(a["id"])
        else:
            db.forget_deferred_question(item["assignment_id"])
    async with _poll_lock:
        for poll in db.unsent_polls(today_iso()):
            if not sending_allowed():
                return
            await send_poll(poll["id"])


# ---------- уведомления об изменениях состава ----------

def _schedule_snapshot(schedule_id: int) -> dict:
    sched = db.get_schedule_by_id(schedule_id)
    participants = [
        {
            "person_id": a["person_id"], "role": a["role"], "kind": a["kind"],
            "slot": a["slot"], "status": a["status"],
        }
        for a in db.assignments_of(schedule_id)
        if a["person_id"] and a["status"] in {"pending", "confirmed"}
    ]
    return {
        "participants": participants,
        "description": sched["description"],
        "service_start": db.service_start_for(sched["team_id"], sched["date"]),
        "rendered_text": scheduler.render(schedule_id, draft=False),
        "rendered_html": scheduler.render(schedule_id, draft=False, mentions=True),
    }




def _participant_title(team_id: int, entry: dict) -> str:
    kind = "стажёр" if entry["kind"] == "trainee" else "роль"
    return f"{scheduler.role_display(team_id, entry['role'])} ({kind})"




async def _notify_role_trainee_change(sched, entry: dict, added: bool):
    if entry["kind"] != "trainee":
        return
    action = "добавлен" if added else "снят"
    text = (
        f"Стажёр {_person_display(entry['person_id'])} {action} "
        f"в роли {esc(scheduler.role_display(sched['team_id'], entry['role']))} "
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


async def _notify_initial_participants(sched, snapshot: dict, auto_ids: Optional[set] = None):
    """Одно понятное сообщение каждому участнику (без серии дублей на разные роли)."""
    auto_ids = auto_ids or set()
    by_person: dict[int, list] = {}
    for entry in snapshot["participants"]:
        by_person.setdefault(entry["person_id"], []).append(entry)
    auto_person_ids = {
        a["person_id"] for a in db.assignments_of(sched["id"])
        if a["id"] in auto_ids and a["person_id"]
    }
    all_rows = db.assignments_of(sched["id"])
    for person_id, entries in by_person.items():
        titles = [_participant_title(sched["team_id"], e) for e in entries]
        roles_joined = ", ".join(dict.fromkeys(titles))
        human = scheduler.human_date(sched["date"])
        if all(e["kind"] == "trainee" for e in entries):
            text = f"Ты назначен стажёром — включён в расписание на {human}: {esc(roles_joined)}."
        else:
            text = f"Ты включён в расписание на {human}: {esc(roles_joined)}."
        if person_id in auto_person_ids:
            text += (
                "\nПричина: автоматически назначен, так как не успел(а) ответить. "
                "Если не сможешь — нажми кнопку ниже или отправь «Не смогу»."
            )
        person_entries_ids = [
            a["id"] for a in all_rows
            if a["person_id"] == person_id and a["status"] in {"pending", "confirmed"}
        ]
        markup = _cancel_only_markup(person_entries_ids[0]) if len(person_entries_ids) == 1 else None
        await _notify_person(person_id, text, reply_markup=markup)


def _entry_key(entry: dict) -> tuple:
    return (entry["person_id"], entry["role"], entry["kind"])


async def _notify_schedule_diff(sched, old: dict, new: dict):
    previous = {_entry_key(p): p for p in old.get("participants", [])}
    current = {_entry_key(p): p for p in new["participants"]}
    prev_by_person: dict = {}
    curr_by_person: dict = {}
    for p in old.get("participants", []):
        prev_by_person.setdefault(p["person_id"], p)
    for p in new["participants"]:
        curr_by_person.setdefault(p["person_id"], p)
    human = scheduler.human_date(sched["date"])
    for key, entry in previous.items():
        if key not in current:
            await _notify_person(
                entry["person_id"],
                f"Тебя сняли с расписания на {human}: {esc(_participant_title(sched['team_id'], entry))}.",
            )
            await _notify_role_trainee_change(sched, entry, added=False)
    for key, entry in current.items():
        before = prev_by_person.get(entry["person_id"])
        if before is None:
            await _notify_person(
                entry["person_id"],
                f"Ты включён в расписание на {human}: {esc(_participant_title(sched['team_id'], entry))}.",
            )
            await _notify_role_trainee_change(sched, entry, added=True)
        elif key not in previous or ("slot" in before and before["slot"] != entry["slot"]):
            await _notify_person(
                entry["person_id"],
                f"Тебя перевели в расписании на {human}: {esc(_participant_title(sched['team_id'], entry))}.",
            )
    if (old.get("description") != new.get("description")
            or old.get("service_start") != new.get("service_start")):
        for person_id in curr_by_person:
            await _notify_person(
                person_id, f"Расписание на {human} обновлено. Проверь актуальную версию."
            )




# ---------- отмена участия через «Не смогу» (pending и confirmed) ----------

async def _cancel_item_by_id(item_kind: str, item_id: int, tg_id: int) -> Optional[str]:
    async with answer_lock:
        if item_kind == "p":
            poll = db.get_poll(item_id)
            if (not poll or poll["tg_id"] != tg_id or poll["status"] not in {"pending", "yes"}
                    or scheduler.service_started(poll["team_id"], poll["date"])):
                return None
            affected = None
            for a in db.assignments_of(poll["schedule_id"]):
                if (a["person_id"] == poll["person_id"] and a["role"] == poll["role"]
                        and a["kind"] == poll["kind"] and a["status"] in {"pending", "confirmed"}):
                    affected = a
                    break
            db.set_poll_status(item_id, "no")
            if affected:
                db.vacate_assignment(affected["id"])
            if poll["kind"] == "responsible":
                db.add_decline(poll["schedule_id"], poll["person_id"], poll["role"])
                db.add_signal("decline", poll["person_id"], poll["role"], poll["date"])
            data = (affected or poll, poll, poll["role"], poll["kind"])
        else:
            a = db.get_assignment(item_id)
            if (not a or a["tg_id"] != tg_id or a["status"] not in {"pending", "confirmed"}
                    or scheduler.service_started(a["team_id"], a["date"])):
                return None
            _decline_sync_db(a)
            data = (a, None, a["role"], a["kind"])
    return data


@router.callback_query(F.data.startswith("cans:"))
async def on_cant_pick(cb: CallbackQuery):
    parts = cb.data.split(":")
    if len(parts) < 3 or parts[1] not in {"a", "p"} or not parts[2].isdigit():
        await _cb_answer(cb, "Некорректная кнопка", show_alert=True)
        return
    item_kind, item_id = parts[1], int(parts[2])
    data = await _cancel_item_by_id(item_kind, item_id, cb.from_user.id)
    if not data:
        await _cb_answer(cb, "Этот пункт уже снят или не твой", show_alert=True)
        return
    row, poll, role_key, kind = data
    sched_id = row["schedule_id"]
    human = scheduler.human_date(row["date"])
    title = _role_title(row["team_id"], role_key)
    await _cb_answer(cb, f"Снял тебя: {title}, {human}")
    await _safe_edit_message(
        cb.message,
        f"❌ Понял, {human} тебя не ставим на «{esc(title)}». Обновил пост расписания.",
        None,
    )
    if poll and cb.message and poll["message_id"] == getattr(cb.message, "message_id", None):
        poll = None
    if poll:
        await _retire_poll_messages(poll)
    await sync_published_schedule(sched_id)
    await sync_service_sheet(sched_id)
    if kind == "responsible":
        await _notify_team_safe(
            row["team_id"],
            f"🔄 {esc(row['name'])} отменил(а) участие на «{esc(title)}» {human}. Слот свободен.",
            role=role_key,
        )
    if kind in ("responsible", "trainee") and "slot" in row.keys():
        await ask_next_replacement(
            sched_id, role_key, row["slot"], kind,
            exclude_person_id=row["person_id"] if kind == "trainee" else None,
        )




async def _handle_cant_serve(message: Message):
    person = db.get_person_by_tg_id(message.from_user.id)
    if not person:
        await message.answer("Не нашёл тебя в списке команды.")
        return
    today = today_iso()
    polls = db.upcoming_polls_for_person(person["id"], today)
    assignments_rows = [
        a for a in (db.get_assignment(x["id"]) for x in db.upcoming_assignments_for_tg(message.from_user.id, today))
        if (a is not None and a["status"] in {"pending", "confirmed"}
                and not scheduler.service_started(a["team_id"], a["date"]))
    ]

    items: list[tuple[str, int, str]] = []
    for a in assignments_rows:
        mark = "✅ " if a["status"] == "confirmed" else ""
        items.append(("a", a["id"], f"❌ {mark}{scheduler.human_date(a['date'])} · {_question_title(a)}"))
    existing_a_keys = {(a["schedule_id"], a["role"], a["kind"]) for a in assignments_rows}
    for p in polls:
        if (p["schedule_id"], p["role"], p["kind"]) in existing_a_keys:
            continue
        items.append(("p", p["id"], f"❌ {scheduler.human_date(p['date'])} · {_role_title(p['team_id'], p['role'])} (предложение)"))

    if not items:
        await message.answer("Сейчас у тебя нет подтверждённых или ожидающих назначений — отменять нечего.")
        return
    if len(items) == 1:
        data = await _cancel_item_by_id(items[0][0], items[0][1], message.from_user.id)
        if not data:
            await message.answer("Этот пункт уже снят.")
            return
        row, poll, role_key, kind = data
        if poll:
            await _retire_poll_messages(poll)
        await sync_published_schedule(row["schedule_id"])
        await sync_service_sheet(row["schedule_id"])
        title = _role_title(row["team_id"], role_key)
        human = scheduler.human_date(row["date"])
        await message.answer(f"Понял, {human} тебя не ставим на «{esc(title)}». Пост расписания обновил.")
        if kind == "responsible":
            await _notify_team_safe(
                row["team_id"],
                f"🔄 {esc(row['name'])} не может на «{esc(title)}» {human}. Слот освобождён.",
                role=role_key,
            )
        if kind in ("responsible", "trainee") and "slot" in row.keys():
            await ask_next_replacement(
                row["schedule_id"], role_key, row["slot"], kind,
                exclude_person_id=row["person_id"] if kind == "trainee" else None,
            )
        return

    rows_kb = [
        [InlineKeyboardButton(text=label[:60], callback_data=f"cans:{code}:{item_id}")]
        for code, item_id, label in items[:15]
    ]
    await message.answer(
        "Выбери, что именно отменить — сниму сразу и обновлю пост:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows_kb),
    )




@router.message(F.chat.type == "private", F.text == CANT_SERVE)
async def on_cant_serve(message: Message):
    await _handle_cant_serve(message)


async def try_text_confirmation(message: Message) -> bool:
    """Принять короткий текстовый ответ «да»/«+»/«смогу» в личке, если есть что подтверждать."""
    raw = (message.text or "").strip().lower().rstrip(".!").strip()
    person = db.get_person_by_tg_id(message.from_user.id)
    if not person:
        return False
    today = today_iso()
    pending = [
        a for a in (db.get_assignment(x["id"]) for x in db.upcoming_assignments_for_tg(message.from_user.id, today))
        if (a is not None and a["status"] == "pending" and a["asked_at"]
                and not scheduler.service_started(a["team_id"], a["date"]))
    ]
    pending_polls = [
        p for p in db.upcoming_polls_for_person(person["id"], today)
        if p["status"] == "pending" and not scheduler.service_started(p["team_id"], p["date"])
    ]
    items: list[tuple[str, object]] = [("a", a) for a in pending]
    own_row_ids = {a["id"] for a in pending}
    for p in pending_polls:
        if p["assignment_id"] not in own_row_ids:
            items.append(("p", p))

    if raw not in _POSITIVE_WORDS and not (raw == "подтверждаю" and items):
        return False
    if not items:
        if raw in _POSITIVE_WORDS:
            await message.answer("Сейчас нет вопросов, которые ждут твоего ответа. Когда понадобишься — напишу.")
            return True
        return False
    if len(items) > 1:
        buttons = []
        for code, obj in items[:10]:
            title = _question_title(obj) if code == "a" else _role_title(obj["team_id"], obj["role"])
            prefix = "ans" if code == "a" else "bq"
            buttons.append([InlineKeyboardButton(
                text=f"✅ {scheduler.human_date(obj['date'])} · {title}"[:64],
                callback_data=f"{prefix}:{obj['id']}:yes",
            )])
        await message.answer(
            "У тебя несколько открытых вопросов — выбери, на какой вопрос отвечаешь «да»:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
        return True

    item_code, obj = items[0]
    if item_code == "p":
        async with answer_lock:
            fresh_poll = db.get_poll(obj["id"])
            if not fresh_poll or fresh_poll["status"] != "pending":
                closed_early = True
            else:
                aid_new, cleared_p, retire_p, err_p = _apply_poll_yes_db(dict(fresh_poll))
                own_poll_d = dict(fresh_poll)
                closed_early = False
        if closed_early:
            await message.answer("Этот вопрос уже закрыт.")
            return True
        if aid_new is None:
            await message.answer(f"⚠️ {err_p or 'Место уже занято'}.")
            return True
        fresh_a = db.get_assignment(aid_new)
        human_p = scheduler.human_date(fresh_a["date"]) if fresh_a else ""
        title_p = _question_title(fresh_a) if fresh_a else _role_title(obj["team_id"], obj["role"])
        await _run_confirm_tasks(aid_new, cleared_p, retire_p, own_poll_d, skip_message_id=None)
        await message.answer(f"✅ Записал тебя на {human_p}: {esc(title_p)}. Пост расписания обновлён.")
        return True

    a = obj
    async with answer_lock:
        fresh = db.get_assignment(a["id"])
        conflict = None
        if not fresh or fresh["status"] != "pending" or not fresh["asked_at"]:
            done_already = True
            cleared, retire, own_poll = [], [], None
        else:
            sched = db.get_schedule_by_id(fresh["schedule_id"])
            conflict = busy_conflict(sched, fresh["role"], fresh["person_id"], except_id=fresh["id"])
            if not conflict:
                cleared, retire, own_poll = _confirm_sync_db(fresh)
                done_already = False
    if conflict:
        await message.answer(f"⚠️ {conflict}")
        return True
    title = _question_title(a)
    human = scheduler.human_date(a["date"])
    if a["message_id"]:
        await _safe_edit_dm(a["tg_id"], a["message_id"], f"✅ Записал: {esc(title)} {human}. Спасибо!", None)
    await message.answer(f"✅ Записал тебя: {esc(title)} на {human}. Пост расписания обновлён.")
    if not done_already:
        await _run_confirm_tasks(a["id"], cleared, retire, own_poll)
    return True


async def clear_displaced_questions(before_rows: list, after_rows: list):
    """Публичная обёртка: снять клавиатуры с вопросов людей, которых убрали из слотов."""
    await _clear_removed_dm_questions(before_rows, after_rows)


async def curator_confirm_assignment(assignment_id: int) -> tuple[bool, str]:
    """Куратор вручную отмечает назначение подтверждённым (для людей без доступа в ЛС)."""
    a = db.get_assignment(assignment_id)
    if not a or not a["person_id"]:
        return False, "Назначение уже неактуально"
    if scheduler.service_started(a["team_id"], a["date"]):
        return False, "Служение началось — используйте «Итоги»"
    async with answer_lock:
        fresh = db.get_assignment(assignment_id)
        if not fresh or fresh["status"] not in {"pending", "confirmed"}:
            return False, "Слот уже пуст или закрыт"
        already = fresh["status"] == "confirmed"
        cleared, retire, own_poll = ([], [], None) if already else _confirm_sync_db(fresh)
    if not already:
        await _run_confirm_tasks(assignment_id, cleared, retire, own_poll)
    else:
        await sync_published_schedule(a["schedule_id"])
        await sync_service_sheet(a["schedule_id"])
    name = fresh["name"] or "Человек"
    return True, f"{name} {'уже подтверждён' if already else 'отмечен подтверждённым ✅'}"
