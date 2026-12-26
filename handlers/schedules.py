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
from notifications import local_now, sending_allowed

log = logging.getLogger("media_bot")
router = Router()


async def show_nearest_card(cb: CallbackQuery, team_id: int):
    """Главный экран служения — сразу карточка ближайшего служения, без лишнего списка."""
    iso = scheduler.nearest_service_date(team_id)
    await show_card(cb, team_id, iso)


@router.callback_query(F.data == "sched")
async def cb_sched(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await show_nearest_card(cb, team_id)
    await cb.answer()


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
    await open_sheet(cb, team_id, iso)


async def _notify_cb_user(cb: CallbackQuery, text: str):
    msg_answer = getattr(cb.message, "answer", None)
    if callable(msg_answer):
        await msg_answer(text)
    else:
        await bot.send_message(cb.from_user.id, text)


def card_text(team_id: int, iso: str, full: bool = True) -> str:
    team = db.get_team(team_id)
    team_name = esc(team["name"]) if team else ""
    head = f"<b>{scheduler.human_date(iso)} · {team_name}</b>"
    s = db.get_schedule(team_id, iso)
    if not s:
        if not full:
            return f"{head}\n\nРасписание ещё не собрано — его подготовит автопилот или куратор."
        lead_days = db.get_int(team_id, "lead_days")
        return (
            f"{head}\n\nРасписания ещё нет (не собрано). Автопилот соберёт его и разошлёт вопросы "
            f"за {lead_days} дн. — или нажми «🎲 Собрать расписание» сейчас.\n"
            "Места можно и забронировать заранее."
        )
    body = esc(scheduler.render(s["id"], draft=True))
    rows = [a for a in db.assignments_of(s["id"]) if a["kind"] != "clean"]
    people_rows = [a for a in rows if a["person_id"]]
    confirmed = sum(1 for a in people_rows if a["status"] == "confirmed")
    vacant = sum(1 for a in rows if a["status"] == "vacant")
    waiting = sum(1 for a in people_rows if a["status"] == "pending")
    status_map = {
        "published": "опубликовано в чате ✅ (обновляется само)",
        "polling": "идёт опрос",
        "ready": "готово",
        "reserved": "бронь мест",
        "draft": "черновик",
    }
    status_label = status_map.get(s["status"], s["status"])
    legend = (
        f"\nСтатус: {status_label}. Подтвердили: <b>{confirmed}</b>, ждут ответа: {waiting}, пусто: {vacant}.\n"
        "<i>✅ подтвердил · ⏳ ждёт · ⚠️ пусто · 🔒 бронь. Люди без лички с ботом видят себя в посте "
        "и могут подтвердить кнопкой «🙋 Могу служить» под ним.</i>"
    )
    return f"{head}\n<pre>{body}</pre>{legend}"


async def need_schedule(cb: CallbackQuery, team_id: int, iso: str):
    s = db.get_schedule(team_id, iso)
    if not s:
        await cb.answer("Этого расписания уже нет — открыл ближайшее", show_alert=True)
        await show_nearest_card(cb, team_id)
    return s


def card_view(team_id: int, iso: str, user_id: int) -> tuple:
    full = can_manage(team_id, user_id)
    return card_text(team_id, iso, full), kb.schedule_card(team_id, iso, full)


async def show_card(cb: CallbackQuery, team_id: int, iso: str):
    text, markup = card_view(team_id, iso, cb.from_user.id)
    await safe_edit(cb, text, markup)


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
    if team_id is None or not await need_schedule(cb, team_id, iso):
        return
    await state.clear()
    await state.set_state(ScheduleDescription.waiting)
    await state.update_data(team_id=team_id, iso=iso)
    await safe_edit(
        cb,
        "Пришли описание к расписанию (например детали для служащих, до 1500 знаков). «очистить» — убрать.",
        kb.cancel_to(f"sc:{iso}:{team_id}"),
    )
    await cb.answer()


@router.message(ScheduleDescription.waiting, lambda m: not (m.text or "").startswith("/"))
async def on_schedule_description(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, iso = data.get("team_id"), data.get("iso")
    await state.clear()
    if team_id:
        await state.update_data(team_id=team_id)
    if not team_id or not can_manage(team_id, message.from_user.id):
        await message.answer("Ввод отменён.")
        return
    value = (message.text or "").strip()[:1500]
    schedule = db.get_schedule(team_id, iso)
    if not schedule:
        await message.answer("Этого расписания уже нет.")
        return
    db.set_schedule_description(schedule["id"], None if value.lower() == "очистить" else value)
    await sync_published_schedule(schedule["id"])
    text, markup = card_view(team_id, iso, message.from_user.id)
    await message.answer(text, reply_markup=markup)


def _parse_kind(raw: str):
    return {"r": "responsible", "t": "trainee", "c": "clean"}.get(
        raw, raw if raw in {"responsible", "trainee", "clean"} else None
    )


@router.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    await cb.answer("Пересобираю…")
    current = db.get_schedule(team_id, iso)
    was_published = bool(current and current["status"] == "published")
    before_rows = db.assignments_of(current["id"]) if current else []

    scheduler.build_draft(team_id, iso, keep_confirmed=True)
    sid = db.get_schedule(team_id, iso)["id"]
    after_rows = db.assignments_of(sid)
    await clear_displaced_questions(before_rows, after_rows)

    if was_published:
        await ask_everyone(sid)
        await sync_published_schedule(sid)
        vacant_titles = [
            r.title for r in db.roles_for_team(team_id)
            if r.key != db.CLEAN_ROLE_KEY and any(
                a["role"] == r.key and a["kind"] == "responsible" and a["status"] == "vacant"
                for a in db.assignments_of(sid)
            )
        ]
        warn = f" ⚠️ Пока не закрыты: {', '.join(vacant_titles)} — ищу людей и обновляю пост." if vacant_titles else ""
        await _notify_cb_user(cb,
            f"Пересобрал расписание на {scheduler.human_date(iso)}: подтверждённые люди сохранены, "
            f"пост в чате обновлён этим же сообщением.{warn}"
        )
    else:
        db.set_schedule_status(sid, "polling")
        sent = await ask_everyone(sid)
        await _notify_cb_user(cb,
            f"Расписание пересобрано. Новых вопросов отправлено: {sent}"
            + (" (остальные отложены до дневного окна)" if not sending_allowed() else "")
        )
    await show_card(cb, team_id, iso)
    await sync_service_sheet(sid)


@router.callback_query(F.data.startswith("as:"))
async def cb_ask_all(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    await cb.answer("Рассылаю…")
    if s["status"] == "reserved":
        scheduler.build_draft(team_id, iso, keep_confirmed=True)
    sent = await ask_everyone(s["id"])
    await show_card(cb, team_id, iso)
    await sync_published_schedule(s["id"])
    await _notify_cb_user(cb, 
        f"Спросил {sent} чел."
        + (" Вопросы отложены до дневного времени." if not sending_allowed()
           else "" if sent else " Новых людей для вопросов нет — все уже спрошены или ответили.")
    )


@router.callback_query(F.data.startswith("rm:"))
async def cb_remind(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    await cb.answer("Проверяю молчунов…")
    escalated = await escalate_silent_assignments(schedule_id=s["id"])
    reminded = await run_reminders(s["id"])
    total = escalated + reminded
    await _notify_cb_user(cb, 
        f"Напомнил {total} чел. (с эскалацией — {escalated})."
        if total else
        "Пока некому напоминать: люди ещё в сроке ожидания, вне окна рассылки или лимит напоминаний исчерпан."
    )


@router.callback_query(F.data.startswith("pb:"))
async def cb_publish(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    await cb.answer("Публикую…")
    if s["status"] == "reserved":
        scheduler.build_draft(team_id, iso, keep_confirmed=True)
    try:
        ok = await publish_schedule(s["id"])
    except Exception as e:
        log.warning("публикация %s не удалась: %s", s["id"], e)
        await _notify_cb_user(cb, f"Не смог опубликовать: {e}")
        await show_card(cb, team_id, iso)
        return
    await show_card(cb, team_id, iso)
    if not ok:
        await _notify_cb_user(cb, "Не закрыты все роли ответственных — поставь людей вручную через «✏️ Изменить».")
        return
    if not db.get_setting(team_id, "publish_chat"):
        await _notify_cb_user(cb, scheduler.render(s["id"], draft=False), parse_mode=None)
        await _notify_cb_user(cb, 
            "Чат публикации не задан — текст выше можешь переслать, либо укажи чат в «⚙️ Настройки» → «📢 Чат»."
        )
        return
    await _notify_cb_user(cb, "Готово, расписание опубликовано — дальше я сам буду обновлять этот пост.")


@router.callback_query(F.data.startswith("sh:"))
async def cb_sheet(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await open_sheet(cb, team_id, iso)


async def open_sheet(cb: CallbackQuery, team_id: int, iso: str):
    """Показать/открыть единый автообновляемый лист служения отдельным сообщением."""
    sid = db.create_schedule(team_id, iso)
    await cb.answer()
    sched = db.get_schedule_by_id(sid)
    if sched["sheet_message_id"] and sched["sheet_chat_id"]:
        ok = await sync_service_sheet(sid)
        if ok:
            await _notify_cb_user(cb, "Лист служения уже открыт ниже — он обновляется сам при каждом изменении.")
            return
    text = scheduler.service_sheet_text(sid)
    target_chat = getattr(getattr(cb.message, "chat", None), "id", None) or cb.from_user.id
    try:
        msg = await bot.send_message(
            target_chat, f"<pre>{esc(text)}</pre>", parse_mode="HTML",
            reply_markup=kb.sheet_markup(team_id, iso, sid),
        )
        db.save_sheet_message(sid, str(target_chat), msg.message_id)
        await _notify_cb_user(cb, "Открыл «📊 Лист» отдельным сообщением ниже — оно всегда показывает актуальный состав.")
    except Exception as e:
        log.warning("не смог открыть лист служения: %s", e)
        await _notify_cb_user(cb, f"Не удалось открыть лист: {e}")


@router.callback_query(F.data.startswith("dl:"))
async def cb_delete(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state)
    if team_id is None:
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    if not cb.data.endswith(":yes"):
        await safe_edit(
            cb,
            f"Удалить расписание на <b>{scheduler.human_date(iso)}</b>?\n\n"
            "Ответы людей будут сброшены, а опубликованный пост в чате — удалён. "
            "Автопилот соберёт это служение заново, пока оно ближайшее.",
            kb.schedule_delete_confirm(team_id, iso),
        )
        await cb.answer()
        return

    for post in db.published_posts(s["id"]):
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
    db.delete_schedule(s["id"])
    await show_nearest_card(cb, team_id)
    await cb.answer("Удалил расписание и его посты")


@router.callback_query(F.data.startswith("ch:"))
async def cb_change(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    if not await need_schedule(cb, team_id, iso):
        return
    await state.clear()
    await state.update_data(team_id=team_id)
    await safe_edit(
        cb,
        f"<b>{scheduler.human_date(iso)}</b> — какое место меняем?\n"
        "Стажёра на это же роль можно повысить прямо в списке кандидатов.",
        kb.slots_menu(team_id, iso, role_scope(team_id, cb.from_user.id)),
    )
    await cb.answer()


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
    kind = _parse_kind(raw_kind)
    if kind is None or not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    role = db.role_by_key(team_id, role_key)
    title = esc(role.title if role else role_key)
    candidates = scheduler.manual_candidates(team_id, role_key, kind, s["date"], s["id"], slot)
    current_row = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot),
        None,
    )
    confirm_id = (
        current_row["id"]
        if current_row and current_row["status"] == "pending" and current_row["person_id"]
        else None
    )
    head = f"<b>{title}</b> на {scheduler.human_date(s['date'])}\n"
    body = (
        "Кого поставить? По нажатию сразу поставлю и спрошу в личку (если он открыт).\n"
        "Можно выбрать свободного стажёра (🌱 повысить) или любого другого свободного человека."
        if candidates else
        "Все активные люди команды уже заняты в этот день. Можно оставить пустым или снять кого-то с другой роли."
    )
    await safe_edit(
        cb,
        head + body,
        kb.candidates_menu(iso, role_key, kind, slot, candidates, team_id, current_assignment_id=confirm_id),
    )
    await cb.answer()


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
    ok, text = await curator_confirm_assignment(aid)
    await cb.answer(text, show_alert=not ok)
    await show_card(cb, tid, a["date"])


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
    kind = _parse_kind(raw_kind)
    if kind is None or not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return

    retire_polls = []
    async with answer_lock:
        rows_now = db.assignments_of(s["id"])
        current_assignment = next(
            (a for a in rows_now if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot),
            None,
        )
        if pid:
            person = db.get_person(pid)
            if not person or person["team_id"] != team_id or not person["active"]:
                invalid_reason = "Человек выключен из расписания или больше не в команде"
            else:
                invalid_reason = None
            if invalid_reason:
                pass
        else:
            person = None
            invalid_reason = None

    # Все проверки и запись — одним синхронным блоком под локом (без сети внутри)
    async with answer_lock:
        rows_now = db.assignments_of(s["id"])
        current_assignment = next(
            (a for a in rows_now if a["role"] == role_key and a["kind"] == kind and a["slot"] == slot),
            None,
        )
        was = current_assignment["person_id"] if current_assignment else None
        error = None
        if pid:
            person = db.get_person(pid)
            if not person or person["team_id"] != team_id or not person["active"]:
                error = "Этого человека нет в активном ростере команды"
        if error is None and pid and pid != was:
            conflict = busy_conflict(s, role_key, pid, except_id=current_assignment["id"] if current_assignment else None)
            if conflict:
                error = conflict
        if error is None and pid == 0 and current_assignment is None:
            error = None

        if error:
            action_kind = "error"
            payload = error
        elif pid == 0:
            if current_assignment:
                db.vacate_assignment(current_assignment["id"])
            action_kind = "empty"
            payload = None
        elif pid == was:
            # Тот же человек: статус и бронь не сбрасываем, повторный вопрос не шлём
            action_kind = "same"
            payload = current_assignment
        else:
            keep_reserved = bool(current_assignment and current_assignment["reserved"])
            if was:
                db.add_signal("manual_remove", was, role_key, iso)
            db.add_signal("manual_add", pid, role_key, iso)
            db.remove_decline(s["id"], pid, role_key)
            # Снимаем человека с других pending-слотов этой даты и его стажёрской строки при повышении
            for old in rows_now:
                if old["person_id"] == pid and old["id"] != (current_assignment["id"] if current_assignment else -1):
                    other_combine = old["kind"] == "clean"
                    if kind == "responsible" and old["kind"] == "trainee":
                        other_combine = False
                    if (old["status"] == "pending" and not other_combine) or (kind == "responsible" and old["kind"] == "trainee"):
                        db.vacate_assignment(old["id"])
            placed = db.place_person(
                s["id"], role_key, slot, pid, "pending",
                kind=kind, reserved=keep_reserved, source="curator",
            )
            # Закрываем чужие открытые предложения на этот слот
            for p in db.polls_of_schedule(s["id"]):
                if p["status"] == "pending" and current_assignment and p["assignment_id"] == current_assignment["id"] and p["person_id"] != pid:
                    db.set_poll_status(p["id"], "closed")
                    retire_polls.append(dict(p))
            action_kind = "placed"
            payload = (placed["id"], keep_reserved)

    if action_kind == "error":
        await cb.answer(payload, show_alert=True)
        return

    await cb.answer("Готово")
    # После ответа на callback — сеть, вопросы, синхронизация поста
    for p in retire_polls:
        await _retire_poll_messages(p)

    if action_kind == "empty":
        await sync_published_schedule(s["id"])
        await sync_service_sheet(s["id"])
        await show_card(cb, team_id, iso)
        await _notify_cb_user(cb, "Оставил место пустым — обновил пост.")
        return

    if action_kind == "same":
        await show_card(cb, team_id, iso)
        await _notify_cb_user(cb, "Этот человек уже стоит на этом месте — статус и бронь сохранил.")
        return

    aid = payload[0]
    await close_person_poll(s["id"], role_key, pid, kind)
    ok = await ask_person(aid)
    if role_key != db.CLEAN_ROLE_KEY and kind != "clean":
        await close_role_polls_if_staffed(s["id"], role_key)
    await sync_published_schedule(s["id"])
    await sync_service_sheet(s["id"])
    await show_card(cb, team_id, iso)
    if ok:
        await _notify_cb_user(cb, f"Поставил {esc(person['name'])} и отправил вопрос в личку — пост обновлён.")
    else:
        await _notify_cb_user(cb, 
            f"Поставил {esc(person['name'])} в слот — человек уже виден в посте расписания. "
            "В личку написать не удалось: пусть нажмёт «🙋 Могу служить» под постом или подтверди его "
            "кнопкой «✅ Подтвердить текущего человека» в этом слоте."
        )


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
    if not db.role_by_key(team_id, role_key) or role_key == db.CLEAN_ROLE_KEY:
        await cb.answer("Этой роли больше нет или это уборка", show_alert=True)
        return
    s = db.get_schedule(team_id, iso)
    if not s or date_cls.fromisoformat(s["date"]) < local_now().date():
        await cb.answer("Этого расписания уже нет или дата прошла", show_alert=True)
        return
    if not can_add_trainee(team_id, role_key, s["id"], cb.from_user.id):
        await cb.answer("Добавлять стажёров может ответственный или куратор", show_alert=True)
        return
    busy = {a["person_id"] for a in db.assignments_of(s["id"]) if a["person_id"] and a["kind"] != "clean" and a["status"] in {"pending", "confirmed"}}
    candidates = scheduler.rank_candidates(
        team_id, role_key, s["date"], busy, db.declined_people(s["id"]), mastery="trainee",
    )
    await state.update_data(team_id=team_id)
    await safe_edit(
        cb,
        f"Стажёр на роль {scheduler.role_display(team_id, role_key)} на {scheduler.human_date(s['date'])}:",
        kb.trainee_candidates_menu(iso, role_key, candidates, team_id),
    )
    await cb.answer()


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
    s = db.get_schedule(team_id, iso)
    if not s or not db.role_by_key(team_id, role_key) or date_cls.fromisoformat(s["date"]) < local_now().date():
        await cb.answer("Этого расписания уже нет или дата прошла", show_alert=True)
        return
    if not can_add_trainee(team_id, role_key, s["id"], cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    person = db.get_person(pid)
    busy = {a["person_id"] for a in db.assignments_of(s["id"]) if a["person_id"] and a["kind"] != "clean" and a["status"] in {"pending", "confirmed"}}
    if not person or person["team_id"] != team_id or pid in busy:
        await cb.answer("Этот человек уже занят на служении или не из команды", show_alert=True)
        return
    async with answer_lock:
        slot = db.next_free_slot(s["id"], role_key, kind="trainee")
        db.place_person(
            s["id"], role_key, slot, pid, "pending",
            kind="trainee", reserved=False, source="curator",
        )
        row = next(
            a for a in db.assignments_of(s["id"])
            if a["role"] == role_key and a["kind"] == "trainee" and a["slot"] == slot
        )
    await ask_person(row["id"])
    await sync_published_schedule(s["id"])
    await sync_service_sheet(s["id"])
    await show_card(cb, team_id, iso)
    await cb.answer("Добавил стажёра (защищён от автоочистки)")


def reservation_candidates(team_id: int, iso: str, role_key: str, slot: int) -> list:
    s = db.get_schedule(team_id, iso)
    rows = db.assignments_of(s["id"]) if s else []
    others = [a for a in rows if not (a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot)]
    busy = {a["person_id"] for a in others
            if a["person_id"] and a["kind"] != "clean" and a["status"] in {"pending", "confirmed"}}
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
    await safe_edit(
        cb,
        "<b>🔒 Бронь мест на будущее</b>\n"
        "Выбери служение — бронь сохранится и попадёт в сборку, когда этот день станет ближайшим. "
        "Сам бот будущие даты не пересобирает.",
        kb.booking_dates_menu(team_id),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("br:") | F.data.startswith("bs:") | F.data.startswith("bp:"))
async def cb_reservation(cb: CallbackQuery, state: FSMContext):
    parts = cb.data.split(":")
    try:
        team_id = int(parts[1])
        if len(parts) > 4:
            slot = int(parts[4])
        else:
            slot = 0
        pid = int(parts[5]) if len(parts) > 5 else None
    except (IndexError, ValueError):
        await cb.answer("Некорректная кнопка", show_alert=True)
        return
    if not can_view(team_id, cb.from_user.id):
        await cb.answer("Нет доступа к команде", show_alert=True)
        return
    iso = parts[2]
    try:
        if date_cls.fromisoformat(iso) < local_now().date():
            await cb.answer("Эта дата уже прошла", show_alert=True)
            return
    except ValueError:
        await cb.answer("Некорректная дата", show_alert=True)
        return
    await state.clear()
    await state.update_data(team_id=team_id)
    action = parts[0]
    if action == "br":
        await safe_edit(
            cb,
            f"<b>{scheduler.human_date(iso)}</b> — выбери место для брони.",
            kb.reservation_slots(team_id, iso, role_scope(team_id, cb.from_user.id)),
        )
        await cb.answer()
        return
    role_key = parts[3]
    if not await require_role(cb, team_id, role_key):
        return
    role = db.role_by_key(team_id, role_key)
    if not role or role.key == db.CLEAN_ROLE_KEY or not 0 <= slot < role.slots:
        await cb.answer("Этого места уже нет", show_alert=True)
        return
    candidates = reservation_candidates(team_id, iso, role_key, slot)
    if action == "bs":
        await safe_edit(
            cb,
            f"<b>{esc(role.title)}</b> на {scheduler.human_date(iso)}\n"
            "За кем забронировать? Бронь переживёт пересборку, вопрос уйдёт при рассылке.",
            kb.reservation_candidates(team_id, iso, role_key, slot, candidates),
        )
        await cb.answer()
        return

    # action == "bp"
    s = db.get_schedule(team_id, iso)
    current = next(
        (a for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["kind"] == "responsible" and a["slot"] == slot),
        None,
    ) if s else None
    if not pid:
        if current and current["reserved"]:
            async with answer_lock:
                db.vacate_assignment(current["id"])
            await sync_published_schedule(current["schedule_id"])
        await show_card(cb, team_id, iso)
        await cb.answer("Бронь снята")
        return
    cand_ids = {p["id"] for p in candidates}
    if pid not in cand_ids and not (current and current["person_id"] == pid and current["reserved"]):
        await cb.answer("Человек занят, отказался или не умеет эту роль", show_alert=True)
        return
    if current and current["reserved"] and current["person_id"] == pid:
        await show_card(cb, team_id, iso)
        await cb.answer("Место уже забронировано")
        return
    sid = s["id"] if s else db.create_schedule(team_id, iso)
    async with answer_lock:
        status = "confirmed" if current and current["person_id"] == pid and current["status"] == "confirmed" else "pending"
        placed = db.place_person(sid, role_key, slot, pid, status, kind="responsible", reserved=True, source="curator")
        if not s or s["status"] == "reserved":
            db.set_schedule_status(sid, "reserved")
        aid = placed["id"]
    await close_person_poll(sid, role_key, pid)
    if s and s["status"] not in {"draft", "reserved"} and status == "pending":
        await ask_person(aid)
    if role_key != db.CLEAN_ROLE_KEY:
        await close_role_polls_if_staffed(sid, role_key)
    await show_card(cb, team_id, iso)
    await sync_published_schedule(sid)
    await cb.answer("Место забронировано")
