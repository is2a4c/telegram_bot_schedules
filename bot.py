"""Телеграм-бот: сам составляет расписание служений, опрашивает людей, ищет замену.

Мультикомандный: у каждой команды свой ростер, роли и настройки. Навигация —
явная иерархия: список команд («menu») → карточка команды → внутри неё уже
расписание/люди/автопилот этой команды. Суперадмины (`config.ADMINS`) видят
и настраивают все команды; куратор — только свою (свои).
"""
import asyncio
import html
import logging
import os
import re
import time
from pathlib import Path
from datetime import date as date_cls, datetime, timedelta
from typing import Optional, Union
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import auto
import db
import keyboards as kb
import max_post
import mirror
import scheduler
from notifications import sending_allowed
from config import (
    ADMINS,
    BOT_TOKEN,
    CHECKLIST_ESCALATE_MINUTES,
    CHECKLIST_REMIND_MINUTES,
    CHECKLIST_REPORT_DELAY_MINUTES,
    DEFAULT_ROLES,
    LEARN_HALF_LIFE_DAYS,
    MAX_API_URL,
    MAX_BOT_TOKEN,
    MAX_CA_FILE,
    MONTHS_NOM,
    NOTIFICATION_END_HOUR,
    NOTIFICATION_START_HOUR,
    NOTIFICATION_TIMEZONE,
    PROXY_URL,
    REMIND_AFTER_HOURS,
    REMIND_CHECK_MINUTES,
    POLLING_TIMEOUT,
    REMIND_MAX,
    REQUEST_TIMEOUT,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("media_bot")

# Канал до Telegram здесь режется по времени жизни соединения: короткие запросы
# проходят, а долгие обрываются. Поэтому свой таймаут и короткий long polling.
# PROXY_URL (опционально) — этот же провайдер ещё и режет часть адресов Telegram
# на уровне сети; если задан, все запросы к Bot API идут через прокси/туннель.
session = AiohttpSession(timeout=REQUEST_TIMEOUT, proxy=PROXY_URL or None)
bot = Bot(BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

BOT_USERNAME = ""  # заполняется в main() — нужен для диплинков вида ?startgroup=

HEARTBEAT = Path(os.getenv("HEARTBEAT_FILE", "/opt/media_bot/heartbeat"))

CANT_SERVE = "❌ Не смогу"
PERSON_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=CANT_SERVE)]], resize_keyboard=True
)

TEAMS_INTRO = (
    "<b>Медиа-расписание</b>\n\n"
    "Выбери команду — внутри карточки всё разбито по разделам: «📅 Служения», "
    "«👥 Команда», «🤖 Автопилот» и «⚙️ Настройки»."
)

HOWTO = (
    "<b>Как это работает</b>\n\n"
    "1. <b>Команда</b> — люди подтягиваются сами из привязанной телеграм-группы "
    "(добавь меня туда админом), либо добавляй вручную. Каждому назначь служения: "
    "<b>основное</b> (ставим в первую очередь) и <b>подмена</b> (умеет, зовём при нехватке).\n"
    "2. <b>Автопилот</b> — выбери дни служений и за сколько дней собирать расписание.\n"
    "3. Дальше я сам: составляю расписание из основных так, чтобы нагрузка "
    "делилась поровну и никто не служил два раза подряд, и спрашиваю сразу всех, "
    "кто может служить в этот день. Слот достаётся первому, кто ответил «смогу»; "
    f"через {REMIND_AFTER_HOURS:g} ч. молчания напоминаю "
    f"(до {REMIND_MAX} раз), на отказ ищу замену по одному среди умеющих.\n"
    "4. Готовое расписание публикую в чат — сам или по твоей кнопке, как выберешь.\n"
    "5. Учусь на твоих правках: если меняешь мой выбор кнопкой «✏️ Заменить», "
    "запоминаю, кого ты ставишь на это служение, и дальше ставлю его сам. "
    "Что выучил — видно в «🧠 Чему я научился», там же можно всё сбросить.\n\n"
    "Если замену найти не из кого — напишу тебе, решать будешь ты.\n\n"
    "Люди должны один раз нажать «Старт» у этого бота — иначе Telegram "
    "не даст мне им написать."
)

ADD_HELP = (
    "<b>Добавить человека</b>\n\n"
    "Самый надёжный способ — <b>перешли мне любое его сообщение</b>: "
    "я сразу возьму имя и смогу ему писать.\n\n"
    "Иначе пришли одно из:\n"
    "• <code>@ник</code> — привяжу, когда он нажмёт «Старт»\n"
    "• его telegram id числом\n"
    "• просто имя — если его нет в Telegram; "
    "тогда про него я буду спрашивать тебя\n"
)

ROLE_HELP = (
    "Пришли одной строкой: <b>эмодзи название количество</b>\n"
    "Например: <code>📹 Оператор 2</code>\n"
    "Количество слотов можно не указывать — возьму 1."
)

WHO_HELP = (
    "Перешли мне любое его сообщение — самый надёжный способ, id возьму сразу.\n"
    "Либо пришли <code>@ник</code> — сработает, если он уже нажимал «Старт» у бота "
    "(иначе я не узнаю его id)."
)

CURATOR_HELP = "<b>Назначить куратора</b>\n\n" + WHO_HELP

ROSTER_TEXT = (
    "<b>Кто в команде</b>\nВыбери человека, чтобы назначить служения.\n"
    "<i>* — подмена</i>"
)


def esc(text) -> str:
    """Экранировать имя/ник: у людей в Telegram встречаются < > &."""
    return html.escape(str(text or ""), quote=False)


# ---------- права ----------

def is_superadmin(user_id: int) -> bool:
    # Никакого «ADMINS пуст — значит, админы все»: это наследие одиночного
    # режима, в мультикомандном оно делало любого куратора суперадмином и
    # открывало ему чужие команды. Без ADMINS суперадминов просто нет.
    return user_id in ADMINS


def can_publish(user_id: int) -> bool:
    """Посты в каналы: суперадмин или назначенный редактор."""
    return is_superadmin(user_id) or db.is_editor(user_id)


def can_manage(team_id: int, user_id: int) -> bool:
    if is_superadmin(user_id):
        return True
    team = db.get_team(team_id)
    return bool(team and team["curator_tg_id"] == user_id)


def role_scope(team_id: int, user_id: int) -> Optional[set]:
    """Чем в команде может управлять пользователь: None — всей командой
    (суперадмин/куратор команды), иначе — ключи ролей, которые он курирует
    (пустое множество — ничем)."""
    if can_manage(team_id, user_id):
        return None
    return db.curated_roles(team_id, user_id)


def can_view(team_id: int, user_id: int) -> bool:
    """Открыть команду: целиком или хотя бы как куратор одной из её ролей."""
    return role_scope(team_id, user_id) != set()


def can_manage_role(team_id: int, role_key: str, user_id: int) -> bool:
    scope = role_scope(team_id, user_id)
    return scope is None or role_key in scope


def can_edit_checklist(team_id: int, role: Optional[str], user_id: int) -> bool:
    """Создавать/менять чек-лист: куратор команды — любой, куратор роли — свой."""
    if role is None:
        return can_manage(team_id, user_id)
    return can_manage_role(team_id, role, user_id)


def can_see_checklist(team_id: int, role: Optional[str], user_id: int) -> bool:
    scope = role_scope(team_id, user_id)
    if scope is None:
        return True
    return bool(role and role in scope)


def can_mark_checklist(
    team_id: int, role: Optional[str], schedule_id: Optional[int], user_id: int
) -> bool:
    """Отмечать пункты: куратор (команды/роли) и тот, кто стоит на роли в этот день."""
    if can_edit_checklist(team_id, role, user_id):
        return True
    if schedule_id is None:
        return False
    return any(
        a["tg_id"] == user_id
        and a["status"] in ("pending", "confirmed")
        and (role is None or a["role"] == role)
        for a in db.assignments_of(schedule_id)
    )


def can_mark_on_date(
    team_id: int, role: Optional[str], schedule_id: Optional[int],
    user_id: int, iso: Optional[str],
) -> bool:
    """Отметки на прошлую дату — только у куратора: история не переписывается."""
    if not can_mark_checklist(team_id, role, schedule_id, user_id):
        return False
    if iso and iso < date_cls.today().isoformat():
        return can_edit_checklist(team_id, role, user_id)
    return True


def has_console_access(user_id: int) -> bool:
    if is_superadmin(user_id) or db.is_editor(user_id):
        return True
    if db.teams_with_curated_roles(user_id):
        return True
    return any(t["curator_tg_id"] == user_id for t in db.all_teams())


def accessible_teams(user_id: int) -> list:
    """Команды, которые этот пользователь может открыть (целиком или как куратор роли)."""
    if is_superadmin(user_id):
        return db.all_teams()
    by_role = db.teams_with_curated_roles(user_id)
    return [t for t in db.all_teams() if t["curator_tg_id"] == user_id or t["id"] in by_role]


async def show_teams_screen(event: Union[CallbackQuery, Message], user_id: int):
    """Список команд — точка входа. Дальше всё (расписание/люди/автопилот)
    открывается только через карточку конкретной команды, никакого
    неявного «текущего» выбора."""
    teams = accessible_teams(user_id)
    su = is_superadmin(user_id)
    publish = can_publish(user_id)
    if not teams and su:
        text = "<b>Команд пока нет</b>\nСоздай первую, чтобы начать."
    elif not teams and publish:
        text = (
            "<b>Редактор каналов</b>\n\n"
            "Можешь публиковать посты с трансляциями в Telegram и MAX. "
            "Нажми «📢 Пост в каналы»."
        )
    else:
        text = TEAMS_INTRO
    markup = kb.teams_menu(teams, su, publish)
    if isinstance(event, CallbackQuery):
        await event.message.edit_text(text, reply_markup=markup)
    else:
        await event.answer(text, reply_markup=markup)


async def require_team(
    event: Union[CallbackQuery, Message], state: FSMContext, role_curator_ok: bool = False
) -> Optional[int]:
    """Команда должна быть выбрана заранее — тапом по ней в списке команд
    (это записывается в FSM-контекст при открытии карточки команды, см. cb_team).
    Если контекст потерян или доступ к этой команде пропал — просто
    возвращаем к списку команд.

    role_curator_ok — экран доступен и куратору роли (он видит команду, но
    менять может только своё — это проверяет уже сам обработчик)."""
    data = await state.get_data()
    team_id = data.get("team_id")
    uid = event.from_user.id
    allowed = can_view if role_curator_ok else can_manage
    if team_id is not None and allowed(team_id, uid):
        return team_id
    await show_teams_screen(event, uid)
    if isinstance(event, CallbackQuery):
        await event.answer()
    return None


async def require_schedule_team(
    cb: CallbackQuery, state: FSMContext, role_curator_ok: bool = False
) -> tuple:
    """(team_id, дата) из кнопки «xx:<дата>[:<team_id>]».

    Кнопки уведомлений несут team_id сами: к нажатию в FSM может быть выбрана
    другая команда (или никакой — после перезапуска), и без него дата
    открылась бы или опубликовалась у чужой команды."""
    parts = cb.data.split(":")
    iso = parts[1]
    if len(parts) < 3:
        return await require_team(cb, state, role_curator_ok), iso
    team_id = int(parts[2])
    allowed = can_view if role_curator_ok else can_manage
    if db.get_team(team_id) and allowed(team_id, cb.from_user.id):
        if (await state.get_data()).get("team_id") != team_id:
            # открытая форма (куратор, человек, роль) взяла бы team_id из
            # контекста — после смены команды ввод ушёл бы в чужую
            await state.set_state(None)
            await state.update_data(team_id=team_id)
        return team_id, iso
    await cb.answer("Эта команда тебе больше недоступна", show_alert=True)
    return None, iso


def ask_keyboard(assignment_id: int, has_checklists: bool = False) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(text="✅ Смогу", callback_data=f"ans:{assignment_id}:yes"),
        InlineKeyboardButton(text="❌ Не смогу", callback_data=f"ans:{assignment_id}:no"),
    ]]
    if has_checklists:
        rows.append([InlineKeyboardButton(
            text="📋 Чек-лист", callback_data=f"clr:{assignment_id}"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_team(
    team_id: int, text: str, markup=None, role: Optional[str] = None
) -> int:
    """Написать куратору команды и всем суперадминам (а если событие про
    конкретную роль — ещё и её кураторам); недоступность одного не мешает
    остальным. Возвращает число доставленных сообщений."""
    team = db.get_team(team_id)
    recipients = set(ADMINS)
    if team and team["curator_tg_id"]:
        recipients.add(team["curator_tg_id"])
    if role:
        recipients.update(db.role_curators(team_id, role))
    delivered = 0
    for admin_id in recipients:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
            delivered += 1
        except Exception as e:
            log.warning("не отправил %s: %s", admin_id, e)
    return delivered


def publish_kwargs(team_id: int) -> dict:
    """message_thread_id для publish_chat, если это конкретная тема форума."""
    thread_id = db.get_setting(team_id, "publish_thread_id")
    return {"message_thread_id": int(thread_id)} if thread_id else {}


# ---------- опрос людей ----------

_question_lock = asyncio.Lock()
_reminder_lock = asyncio.Lock()
_answer_lock = asyncio.Lock()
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


async def _ask_person(assignment_id: int) -> bool:
    """Спросить назначенного человека, сможет ли он служить. True — сообщение ушло."""
    a = db.get_assignment(assignment_id)
    if (not a or not a["person_id"] or a["status"] != "pending"
            or a["asked_at"] or a["date"] < date_cls.today().isoformat()):
        return False
    if not sending_allowed():
        db.defer_question(assignment_id, a["person_id"])
        return False
    existing_poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"])
    if existing_poll and existing_poll["status"] == "pending":
        return True               # вопрос уже отправлен рассылкой
    db.forget_deferred_question(assignment_id)
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    emoji = role.emoji if role else ""
    if not a["tg_id"]:
        await notify_team(
            a["team_id"],
            f"⚠️ {esc(a['name'])} не нажимал «Старт» у бота — спроси его сам "
            f"про «{title}» на {scheduler.human_date(a['date'])}.",
            role=a["role"],
        )
        return False
    text = (
        f"Привет, {esc(a['name'])}! 🙌\n\n"
        f"На <b>{scheduler.human_date(a['date'])}</b> тебя ставим на служение: "
        f"{emoji} <b>{title}</b>.\n\nСможешь послужить?"
    )
    try:
        await bot.send_message(
            a["tg_id"], text,
            reply_markup=ask_keyboard(assignment_id, db.has_checklists(a["team_id"], a["role"])),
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
    db.mark_asked(assignment_id, datetime.now().isoformat(timespec="seconds"))
    return True


def poll_keyboard(poll_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Смогу", callback_data=f"bq:{poll_id}:yes"),
        InlineKeyboardButton(text="❌ Не смогу", callback_data=f"bq:{poll_id}:no"),
    ]])


async def send_poll(poll_id: int, slots: int = 1) -> bool:
    """Отправить вопрос «кто сможет» одному кандидату. True — сообщение ушло."""
    poll = db.get_poll(poll_id)
    if not poll or poll["status"] != "pending" or poll["message_id"]:
        return False
    if not sending_allowed():
        return False
    if not scheduler.open_slots(poll["schedule_id"], poll["role"]):
        db.set_poll_status(poll_id, "closed")
        return False
    role = db.role_by_key(poll["team_id"], poll["role"])
    title = role.title if role else poll["role"]
    emoji = role.emoji if role else ""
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
    if slots == 1:
        need = f"нужен человек: {emoji} <b>{title}</b>"
    else:
        word = "человека" if slots < 5 else "человек"
        need = f"нужно {slots} {word}: {emoji} <b>{title}</b>"
    text = (
        f"Привет, {esc(poll['name'])}! 🙌\n\n"
        f"На <b>{human}</b> {need}.\n\n"
        "Сможешь послужить? Кто первый ответит «✅ Смогу» — того и ставим."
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


async def open_role_polls(schedule_id: int, role_key: str) -> int:
    """Спросить всех, кто в теории может служить эту роль в этот день.

    Один вопрос на человека и роль: слоты роли достаются тем, кто ответил
    «смогу» первым. Повторный вызов не рассылает вопрос заново.
    """
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return 0
    if sched["date"] < date_cls.today().isoformat():
        return 0
    role = db.role_by_key(sched["team_id"], role_key)
    if not role or role.text_input:
        return 0
    slots = scheduler.open_slots(schedule_id, role_key)
    if not slots:
        return 0
    candidates = scheduler.broadcast_candidates(sched["team_id"], role_key, sched["date"])
    missing = [p for p in candidates if not p["tg_id"]]
    candidates = [p for p in candidates if p["tg_id"]]
    if missing:
        names = ", ".join(esc(p["name"]) for p in missing)
        await notify_team(
            sched["team_id"],
            f"⚠️ Не нажимали «Старт» у бота: {names}. "
            f"Спроси их про «{role.title}» на {scheduler.human_date(sched['date'])} сам.",
            role=role_key,
        )
    if not candidates:
        for slot in slots:
            db.put_assignment(schedule_id, role_key, slot, None, "vacant")
        return 0
    poll_ids = []
    for person in candidates:
        existing = db.poll_for(schedule_id, role_key, person["id"])
        if existing:
            if existing["status"] != "closed":
                continue
            db.reopen_poll(existing["id"])
            poll_ids.append(existing["id"])
        else:
            poll_ids.append(db.create_poll(schedule_id, role_key, person["id"]))
    sent = 0
    for poll_id in poll_ids:
        if await send_poll(poll_id, len(slots)):
            sent += 1
        await asyncio.sleep(0.05)
    return sent


async def ask_everyone(schedule_id: int) -> int:
    async with _poll_lock:
        return await _ask_everyone(schedule_id)


async def _ask_everyone(schedule_id: int) -> int:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return 0
    sent = 0
    for role in db.roles_for_team(sched["team_id"]):
        if role.text_input:
            continue
        sent += await open_role_polls(schedule_id, role.key)
    # бронь не размывается: её подтверждаем адресно
    for a in db.assignments_of(schedule_id):
        if a["status"] == "pending" and a["person_id"] and a["reserved"]:
            if await ask_person(a["id"]):
                sent += 1
            await asyncio.sleep(0.05)
    db.set_schedule_status(schedule_id, "polling")
    return sent


def _role_from_serving(team_id: int, role_key: str) -> bool:
    role = db.role_by_key(team_id, role_key)
    return bool(role and role.pick_from_serving)


def _clear_provisional(sched, role_key: str, person_id: int):
    """Убрать человека из черновых назначений, которые он уже не сможет взять."""
    from_serving = _role_from_serving(sched["team_id"], role_key)
    normal = {
        r.key for r in db.roles_for_team(sched["team_id"])
        if not r.pick_from_serving and not r.text_input
    }
    for a in db.assignments_of(sched["id"]):
        if (a["person_id"] != person_id or a["status"] != "pending"
                or a["reserved"]):
            continue
        if a["role"] == role_key or (not from_serving and a["role"] in normal):
            db.put_assignment(sched["id"], a["role"], a["slot"], None, "vacant")


def _needs_main_role(sched, role_key: str, person_id: int) -> bool:
    """Доп. роль («уборка») подтверждаем только тем, у кого уже есть основное."""
    role = db.role_by_key(sched["team_id"], role_key)
    if not role or not role.pick_from_serving:
        return False
    normal = {
        r.key for r in db.roles_for_team(sched["team_id"])
        if not r.pick_from_serving and not r.text_input
    }
    return not any(
        a["person_id"] == person_id and a["role"] in normal
        and a["status"] == "confirmed"
        for a in db.assignments_of(sched["id"])
    )


def _busy_conflict(sched, role_key: str, person_id: int,
                   except_id: Optional[int] = None) -> Optional[str]:
    from_serving = _role_from_serving(sched["team_id"], role_key)
    rows = db.assignments_of(sched["id"])
    if from_serving and _needs_main_role(sched, role_key, person_id):
        return "Сначала подтверди основное служение в этот день."
    for a in rows:
        if (a["person_id"] != person_id or a["id"] == except_id
                or (a["status"] != "confirmed" and not a["reserved"])):
            continue
        if a["role"] == role_key:
            return "Ты уже стоишь на этом служении в другом слоте."
        # доп. служение («уборка») не мешает подтвердить основное
        if not from_serving and not _role_from_serving(sched["team_id"], a["role"]):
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


async def _close_person_poll(schedule_id: int, role_key: str, person_id: int):
    """Перед адресным вопросом убрать общий вопрос, чтобы не было двух кнопок."""
    poll = db.poll_for(schedule_id, role_key, person_id)
    if poll and poll["status"] == "pending":
        await _close_poll(poll)


async def _close_role_polls_if_staffed(schedule_id: int, role_key: str):
    """Все слоты роли заняты (в т.ч. бронями) — висящие вопросы больше не нужны."""
    sched = db.get_schedule_by_id(schedule_id)
    role = db.role_by_key(sched["team_id"], role_key) if sched else None
    if not sched or not role:
        return
    occupied = {
        a["slot"] for a in db.assignments_of(schedule_id)
        if a["role"] == role_key and a["person_id"]
        and (a["status"] == "confirmed" or a["reserved"])
    }
    if len(occupied) < role.slots:
        return
    for p in db.polls_of_schedule(schedule_id):
        if p["role"] == role_key and p["status"] == "pending":
            await _close_poll(p)


async def _clear_stale_extras(sched, person_id: int):
    """У человека не осталось основного служения — снимаем доп. роли."""
    if not sched or not person_id:
        return
    rows = db.assignments_of(sched["id"])
    normal = {
        r.key for r in db.roles_for_team(sched["team_id"])
        if not r.pick_from_serving and not r.text_input
    }
    if any(a["person_id"] == person_id and a["role"] in normal
           and a["status"] in {"pending", "confirmed"} for a in rows):
        return
    for a in rows:
        if (a["person_id"] == person_id
                and a["status"] in {"pending", "confirmed"}
                and _role_from_serving(sched["team_id"], a["role"])):
            db.put_assignment(sched["id"], a["role"], a["slot"], None, "vacant")
    for p in db.polls_of_schedule(sched["id"]):
        if (p["person_id"] == person_id and p["status"] == "pending"
                and _role_from_serving(sched["team_id"], p["role"])):
            await _close_poll(p)


async def _close_losing_polls(sched, role_key: str, winner_id: int,
                              winner_poll_id: Optional[int] = None):
    """Закрыть вопросы проигравших: роль набрана или человек уже занят."""
    from_serving = _role_from_serving(sched["team_id"], role_key)
    filled = not scheduler.open_slots(sched["id"], role_key)
    for p in db.polls_of_schedule(sched["id"]):
        if p["status"] != "pending" or p["id"] == winner_poll_id:
            continue
        if p["role"] == role_key:
            if filled:
                await _close_poll(p)
        elif p["person_id"] == winner_id and not from_serving:
            if not _role_from_serving(sched["team_id"], p["role"]):
                await _close_poll(p)


async def ask_next_replacement(schedule_id: int, role_key: str, slot: int) -> bool:
    """Запасной путь: позвать следующего умеющего по одному, как раньше."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched or sched["date"] < date_cls.today().isoformat():
        return False
    role = db.role_by_key(sched["team_id"], role_key)
    title = role.title if role else role_key
    human = scheduler.human_date(sched["date"])
    busy = db.busy_people(schedule_id)
    same_role = {
        a["person_id"] for a in db.assignments_of(schedule_id)
        if a["role"] == role_key and a["slot"] != slot and a["person_id"]
    }
    declined = db.declined_people(schedule_id) | same_role
    candidates = scheduler.rank_candidates(
        sched["team_id"], role_key, sched["date"], busy, declined,
    )
    for person in candidates:
        poll = db.poll_for(schedule_id, role_key, person["id"])
        if poll and poll["status"] in {"pending", "yes", "no"}:
            continue                      # этого уже спросили или он ответил
        db.put_assignment(schedule_id, role_key, slot, person["id"], "pending")
        a = next(
            x for x in db.assignments_of(schedule_id)
            if x["role"] == role_key and x["slot"] == slot
        )
        if await ask_person(a["id"]):
            await notify_team(
                sched["team_id"],
                f"🔄 Ищу замену на «{title}» {human}: спрашиваю {esc(person['name'])}.",
                role=role_key,
            )
            return True
        if any(q["assignment_id"] == a["id"] for q in db.deferred_questions()):
            return False                  # ночью вопрос отложен — спросим днём
        db.put_assignment(schedule_id, role_key, slot, None, "vacant")
    if db.pending_polls_for_role(schedule_id, role_key):
        await notify_team(
            sched["team_id"],
            f"🔄 Остальные на «{title}» {human} уже спрошены — жду ответа.",
            role=role_key,
        )
        return False
    db.put_assignment(schedule_id, role_key, slot, None, "vacant")
    await notify_team(
        sched["team_id"],
        f"🚨 На «{title}» {human} больше некого спросить. Нужно решить вручную.",
        markup=kb.open_schedule(sched["team_id"], sched["date"]),
        role=role_key,
    )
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
    if poll["person_id"] not in {p["id"] for p in db.people_for_role(sched["team_id"], poll["role"])}:
        db.set_poll_status(poll["id"], "closed")
        await cb.message.edit_text("⚠️ Кажется, ты больше не отмечен(а) на это служение.")
        await cb.answer()
        return
    if _needs_main_role(sched, poll["role"], poll["person_id"]):
        # вопрос не закрываем: человек сможет нажать ещё раз после основного
        await cb.answer(
            "Сначала подтверди основное служение в этот день.", show_alert=True
        )
        return
    conflict = _busy_conflict(sched, poll["role"], poll["person_id"])
    if conflict:
        db.set_poll_status(poll["id"], "closed")
        await cb.message.edit_text(f"⚠️ {conflict}")
        await cb.answer()
        return
    slots = scheduler.open_slots(sched["id"], poll["role"])
    if not slots:
        await _close_poll(poll)
        await cb.answer("Место уже заняли", show_alert=True)
        return

    slot = slots[0]
    person_id = poll["person_id"]
    previous = next(
        (x for x in db.assignments_of(sched["id"])
         if x["role"] == poll["role"] and x["slot"] == slot),
        None,
    )
    db.put_assignment(sched["id"], poll["role"], slot, person_id, "confirmed")
    db.add_signal("confirm", person_id, poll["role"], sched["date"])
    _clear_provisional(sched, poll["role"], person_id)
    if (previous and previous["person_id"] and previous["person_id"] != person_id
            and not _role_from_serving(sched["team_id"], poll["role"])):
        await _clear_stale_extras(sched, previous["person_id"])
    db.set_poll_status(poll["id"], "yes")

    if poll["message_id"] and cb.message.message_id != poll["message_id"]:
        try:
            await bot.delete_message(poll["tg_id"], poll["message_id"])
        except Exception:
            pass
    a = next(
        x for x in db.assignments_of(sched["id"])
        if x["role"] == poll["role"] and x["slot"] == slot
    )
    markup = (
        kb.assignment_checklists(a["id"])
        if db.has_checklists(sched["team_id"], poll["role"]) else None
    )
    kwargs = {"reply_markup": markup} if markup else {}
    try:
        await cb.message.edit_text(
            f"✅ Записал: ты служишь <b>{role.title}</b> "
            f"{scheduler.human_date(sched['date'])}. Спасибо!",
            **kwargs,
        )
    except TelegramBadRequest:
        pass
    await ensure_person_keyboard(person_id, poll["tg_id"])
    await _close_losing_polls(sched, poll["role"], person_id, poll["id"])
    await notify_team(
        sched["team_id"],
        f"✅ {esc(poll['name'])} подтвердил «{role.title}» на "
        f"{scheduler.human_date(sched['date'])}.",
        role=poll["role"],
    )
    await cb.answer("Записал")


async def _apply_poll_no(poll, cb: CallbackQuery):
    sched = db.get_schedule_by_id(poll["schedule_id"])
    human = scheduler.human_date(poll["date"])
    db.set_poll_status(poll["id"], "no")
    db.add_decline(poll["schedule_id"], poll["person_id"], poll["role"])
    db.add_signal("decline", poll["person_id"], poll["role"], poll["date"])
    if sched:
        for a in db.assignments_of(sched["id"]):
            if (a["role"] == poll["role"] and a["person_id"] == poll["person_id"]
                    and a["status"] == "pending"):
                db.put_assignment(sched["id"], a["role"], a["slot"], None, "vacant")
        if not _role_from_serving(sched["team_id"], poll["role"]):
            await _clear_stale_extras(sched, poll["person_id"])
    await cb.message.edit_text(f"❌ Понял, {human} тебя не ставим.")
    await cb.answer()
    if not sched or db.pending_polls_for_role(sched["id"], poll["role"]):
        return
    # все, кого спрашивали разом, ответили — дальше по одному
    for slot in scheduler.open_slots(sched["id"], poll["role"]):
        await ask_next_replacement(sched["id"], poll["role"], slot)


@dp.callback_query(F.data.startswith("bq:"))
async def on_poll_answer(cb: CallbackQuery):
    _, pid, verdict = cb.data.split(":")
    async with _answer_lock:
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


@dp.callback_query(F.data.startswith("ans:"))
async def on_answer(cb: CallbackQuery):
    async with _answer_lock:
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

    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    human = scheduler.human_date(a["date"])

    if verdict == "yes":
        sched = db.get_schedule_by_id(a["schedule_id"])
        if sched and _needs_main_role(sched, a["role"], a["person_id"]):
            await cb.answer(
                "Сначала подтверди основное служение в этот день.", show_alert=True
            )
            return
        conflict = (
            _busy_conflict(sched, a["role"], a["person_id"], except_id=a["id"])
            if sched else None
        )
        if conflict:
            db.put_assignment(a["schedule_id"], a["role"], a["slot"], None, "vacant")
            if sched and not _role_from_serving(sched["team_id"], a["role"]):
                await _clear_stale_extras(sched, a["person_id"])
            await cb.message.edit_text(f"⚠️ {conflict}")
            await cb.answer(conflict, show_alert=True)
            await ask_next_replacement(a["schedule_id"], a["role"], a["slot"])
            return
        db.set_assignment_status(a["id"], "confirmed")
        db.add_signal("confirm", a["person_id"], a["role"], a["date"])
        if sched:
            _clear_provisional(sched, a["role"], a["person_id"])
            poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"])
            if poll and poll["status"] == "pending":
                db.set_poll_status(poll["id"], "yes")
                await _delete_poll_messages(poll)
            await _close_losing_polls(sched, a["role"], a["person_id"])
        markup = (
            kb.assignment_checklists(a["id"])
            if db.has_checklists(a["team_id"], a["role"]) else None
        )
        kwargs = {"reply_markup": markup} if markup else {}
        await cb.message.edit_text(
            f"{cb.message.html_text}\n\n✅ Записал: ты служишь <b>{title}</b> {human}. Спасибо!",
            **kwargs,
        )
        await ensure_person_keyboard(a["person_id"], a["tg_id"])
        await notify_team(
            a["team_id"], f"✅ {esc(a['name'])} подтвердил «{title}» на {human}.", role=a["role"]
        )
        await cb.answer()
        return

    db.set_assignment_status(a["id"], "declined")
    db.add_decline(a["schedule_id"], a["person_id"], a["role"])
    db.add_signal("decline", a["person_id"], a["role"], a["date"])
    db.forget_deferred_question(a["id"])
    await cb.message.edit_text(
        f"{cb.message.html_text}\n\n❌ Понял, {human} тебя не ставим."
    )
    await cb.answer()

    db.put_assignment(a["schedule_id"], a["role"], a["slot"], None, "vacant")
    poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"])
    if poll and poll["status"] == "pending":
        db.set_poll_status(poll["id"], "no")
        await _delete_poll_messages(poll)
    sched = db.get_schedule_by_id(a["schedule_id"])
    if sched and not _role_from_serving(sched["team_id"], a["role"]):
        await _clear_stale_extras(sched, a["person_id"])

    await notify_team(
        a["team_id"],
        f"🔄 {esc(a['name'])} не может «{title}» на {human}. Ищу замену.",
        role=a["role"],
    )
    await ask_next_replacement(a["schedule_id"], a["role"], a["slot"])


# ---------- напоминания ----------

async def send_reminder(rows) -> bool:
    if not sending_allowed():
        return False
    lines = [f"{esc(rows[0]['name'])}, напоминаю про служение 🙏", ""]
    buttons = []
    for a in rows:
        role = db.role_by_key(a["team_id"], a["role"])
        title = role.title if role else a["role"]
        label = f"{scheduler.human_date(a['date'])} · {title}"
        lines.append(esc(label))
        buttons.append([
            InlineKeyboardButton(text=f"✅ {label}", callback_data=f"ans:{a['id']}:yes"),
            InlineKeyboardButton(text=f"❌ {title}", callback_data=f"ans:{a['id']}:no"),
        ])
        if db.has_checklists(a["team_id"], a["role"]):
            buttons.append([InlineKeyboardButton(
                text=f"📋 Чек-лист · {label}", callback_data=f"clr:{a['id']}"
            )])
    lines.extend(["", "Ответь, пожалуйста — если не сможешь, я успею найти замену."])
    try:
        await bot.send_message(rows[0]["tg_id"], "\n".join(lines),
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    except Exception as e:
        log.warning("напоминание не ушло %s: %s", rows[0]["name"], e)
        return False
    for a in rows:
        db.mark_reminded(a["id"], datetime.now().isoformat(timespec="seconds"))
        if a["remind_count"] + 1 >= REMIND_MAX:
            await notify_team(
                a["team_id"],
                f"🔔 {esc(a['name'])} молчит про «{esc(a['role'])}» на "
                f"{scheduler.human_date(a['date'])}. Дальше не тревожу — стоит спросить лично.",
                role=a["role"],
            )
    return True


async def send_poll_reminder(rows) -> bool:
    if not sending_allowed():
        return False
    alive = []
    for p in rows:
        if scheduler.open_slots(p["schedule_id"], p["role"]):
            alive.append(p)
        else:
            db.set_poll_status(p["id"], "closed")
    rows = alive
    if not rows:
        return False
    lines = [f"{esc(rows[0]['name'])}, напоминаю про служение 🙏", ""]
    buttons = []
    for p in rows:
        role = db.role_by_key(p["team_id"], p["role"])
        title = role.title if role else p["role"]
        label = f"{scheduler.human_date(p['date'])} · {title}"
        lines.append(esc(label))
        buttons.append([
            InlineKeyboardButton(text=f"✅ {label}", callback_data=f"bq:{p['id']}:yes"),
            InlineKeyboardButton(text=f"❌ {title}", callback_data=f"bq:{p['id']}:no"),
        ])
    lines.extend(["", "Ответь, пожалуйста — если не сможешь, я успею найти замену."])
    try:
        msg = await bot.send_message(
            rows[0]["tg_id"], "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    except Exception as e:
        log.warning("напоминание не ушло %s: %s", rows[0]["name"], e)
        return False
    now = datetime.now().isoformat(timespec="seconds")
    for p in rows:
        db.mark_poll_reminded(p["id"], now, msg.message_id)
        if p["remind_count"] + 1 >= REMIND_MAX:
            await notify_team(
                p["team_id"],
                f"🔔 {esc(p['name'])} молчит про «{p['role']}» на "
                f"{scheduler.human_date(p['date'])}. Дальше не тревожу — стоит спросить лично.",
                role=p["role"],
            )
    return True


async def run_reminders(schedule_id: int = None) -> int:
    async with _reminder_lock:
        if not sending_allowed():
            return 0
        now = datetime.now()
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
            if (r["schedule_id"], r["role"], r["person_id"]) not in polled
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
            slots = scheduler.open_slots(poll["schedule_id"], poll["role"])
            if slots:
                await send_poll(poll["id"], len(slots))
            else:
                db.set_poll_status(poll["id"], "closed")


_checklist_lock = asyncio.Lock()
_checklist_attempts = {}
_checklist_control_attempts = {}
MAX_CHECKLIST_ATTEMPTS = 3
CHECKLIST_GRACE_SECONDS = 10 * 60


async def send_checklist_trackers() -> int:
    """Разослать чек-листы ответственным, у кого наступило время отправки."""
    async with _checklist_lock:
        if not sending_allowed():
            return 0
        now = datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE))
        now_hhmm = now.strftime("%H:%M")
        window_start = NOTIFICATION_START_HOUR * 60
        window_end = NOTIFICATION_END_HOUR * 60
        rows = db.pending_checklist_sends(now.date().isoformat())
        seen, sent = set(), 0
        for row in rows:
            key = (row["checklist_id"], row["schedule_id"], row["tg_id"])
            if key in seen:
                continue
            seen.add(key)
            service_start = db.service_start_for(row["team_id"], row["date"])
            due, _ = checklist_rule(row, service_start)
            if not due or due > now_hhmm:
                continue
            if (date_cls.fromisoformat(row["date"]).weekday()
                    not in db.checklist_weekdays(row)):
                continue
            due_minutes = clock_minutes(due)
            if not (window_start <= due_minutes < window_end):
                continue
            # «за N минут» — только до начала служения; позже уже неактуально.
            if (row["send_before"] is not None and service_start
                    and now_hhmm >= service_start):
                continue
            role = db.role_by_key(row["team_id"], row["assignment_role"])
            role_label = f"{role.emoji} {role.title}" if role else row["assignment_role"]
            text = (
                f"🔔 {esc(row['name'])}, сегодня ты служишь {esc(role_label)}.\n\n"
                f"Открой чек-лист «{esc(row['title'])}» и отметь, что проверил."
            )
            try:
                await bot.send_message(
                    row["tg_id"], text,
                    reply_markup=kb.open_checklist(
                        row["team_id"], row["checklist_id"], row["date"],
                        row["assignment_id"],
                    ),
                )
            except Exception as e:
                attempts = _checklist_attempts.get(key, 0) + 1
                _checklist_attempts[key] = attempts
                log.warning(
                    "чек-лист не ушёл %s (попытка %s/%s): %s",
                    row["name"], attempts, MAX_CHECKLIST_ATTEMPTS, e,
                )
                if attempts >= MAX_CHECKLIST_ATTEMPTS:
                    db.mark_checklist_failed(
                        row["checklist_id"], row["schedule_id"], row["tg_id"]
                    )
                    _checklist_attempts.pop(key, None)
                    if db.claim_checklist_failure(
                        row["checklist_id"], row["schedule_id"], row["tg_id"]
                    ):
                        delivered = await notify_team(
                            row["team_id"],
                            f"⚠️ Не смог отправить чек-лист "
                            f"«{esc(row['title'])}» на "
                            f"{scheduler.human_date(row['date'])}: "
                            f"{esc(row['name'])} его не получил.\n"
                            f"Причина: {esc(str(e))}.\n"
                            "Открой чек-лист и отправь вручную.",
                            markup=kb.open_checklist(
                                row["team_id"], row["checklist_id"],
                                row["date"], row["assignment_id"],
                            ),
                            role=row["checklist_role"],
                        )
                        if not delivered:
                            db.release_checklist_failure(
                                row["checklist_id"], row["schedule_id"],
                                row["tg_id"],
                            )
                continue
            db.mark_checklist_sent(
                row["checklist_id"], row["schedule_id"], row["tg_id"]
            )
            _checklist_attempts.pop(key, None)
            sent += 1
            await asyncio.sleep(0.05)
        return sent


async def send_checklist_controls() -> int:
    """Напомнить ответственному о незакрытых пунктах и позвать куратора,
    если к началу служения чек-лист так и не закрыт. Работает только для
    служений с заданным временем начала — иначе не от чего отсчитывать."""
    if not sending_allowed():
        return 0
    now = datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE))
    rows = db.checklist_control_rows(now.date().isoformat())
    if not rows:
        return 0
    groups: dict = {}
    for row in rows:
        groups.setdefault((row["checklist_id"], row["schedule_id"]), []).append(row)
    now_minutes = now.hour * 60 + now.minute
    sent = 0
    for group in groups.values():
        row = group[0]
        start = db.service_start_for(row["team_id"], row["date"])
        if not start:
            continue
        if (date_cls.fromisoformat(row["date"]).weekday()
                not in db.checklist_weekdays(row)):
            continue
        left = clock_minutes(start) - now_minutes
        if left <= 0 or left > CHECKLIST_REMIND_MINUTES:
            continue
        unmarked = row["total"] - row["marked"]
        if unmarked > 0:
            now_naive = datetime.now()
            seen = set()
            for item in group:
                if item["tg_id"] in seen:
                    continue
                seen.add(item["tg_id"])
                if item["reminded_at"]:
                    continue
                # Не тревожим сразу после первой отправки: человек только что
                # получил чек-лист и ещё не успел его открыть.
                sent_at = datetime.fromisoformat(item["sent_at"])
                if (now_naive - sent_at).total_seconds() < CHECKLIST_GRACE_SECONDS:
                    continue
                text = (
                    f"🔔 <b>{esc(item['title'])}</b> на "
                    f"{scheduler.human_date(item['date'])}. "
                    f"Не отмечено: {unmarked} из {item['total']}. "
                    "Открой чек-лист и отметь, что проверил."
                )
                key = (item["checklist_id"], item["schedule_id"], item["tg_id"])
                try:
                    await bot.send_message(
                        item["tg_id"], text,
                        reply_markup=kb.open_checklist(
                            item["team_id"], item["checklist_id"],
                            item["date"], item["assignment_id"],
                        ),
                    )
                except Exception as e:
                    attempts = _checklist_control_attempts.get(key, 0) + 1
                    _checklist_control_attempts[key] = attempts
                    log.warning(
                        "напоминание о чек-листе не ушло %s (попытка %s/%s): %s",
                        item["name"], attempts, MAX_CHECKLIST_ATTEMPTS, e,
                    )
                    if attempts >= MAX_CHECKLIST_ATTEMPTS:
                        db.mark_checklist_reminded(
                            item["checklist_id"], item["schedule_id"], item["tg_id"]
                        )
                        _checklist_control_attempts.pop(key, None)
                    continue
                db.mark_checklist_reminded(
                    item["checklist_id"], item["schedule_id"], item["tg_id"]
                )
                _checklist_control_attempts.pop(key, None)
                sent += 1
        if left > CHECKLIST_ESCALATE_MINUTES:
            continue
        if any(item["escalated_at"] for item in group):
            continue
        if unmarked == 0 and not row["issues"]:
            continue
        names = ", ".join(esc(n) for n in sorted({item["name"] for item in group}))
        problem = []
        if unmarked:
            problem.append(f"не отмечено {unmarked} из {row['total']}")
        if row["issues"]:
            problem.append(f"проблем: {row['issues']}")
        text = (
            f"⚠️ Чек-лист <b>{esc(row['title'])}</b> на "
            f"{scheduler.human_date(row['date'])} не закрыт: "
            f"{', '.join(problem)}.\nОтвечают: {names}."
        )
        delivered = await notify_team(
            row["team_id"], text,
            markup=kb.open_checklist(
                row["team_id"], row["checklist_id"],
                row["date"], row["assignment_id"],
            ),
            role=row["checklist_role"],
        )
        if delivered:
            db.mark_checklist_escalated(row["checklist_id"], row["schedule_id"])
            sent += 1
    return sent


async def send_checklist_reports() -> int:
    """Итог по чек-листу после служения — один раз, только если есть проблемы."""
    if not sending_allowed():
        return 0
    now = datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE))
    today = now.date().isoformat()
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    rows = (
        db.checklist_control_rows(today)
        + db.checklist_control_rows(yesterday)
    )
    if not rows:
        return 0
    groups: dict = {}
    for row in rows:
        groups.setdefault((row["checklist_id"], row["schedule_id"]), []).append(row)
    now_minutes = now.hour * 60 + now.minute
    sent = 0
    for group in groups.values():
        row = group[0]
        if any(item["reported_at"] for item in group):
            continue
        start = db.service_start_for(row["team_id"], row["date"])
        if not start:
            continue
        if (date_cls.fromisoformat(row["date"]).weekday()
                not in db.checklist_weekdays(row)):
            continue
        if row["date"] == today:
            start_minutes = clock_minutes(start)
            window_end = NOTIFICATION_END_HOUR * 60
            if start_minutes >= window_end:
                continue
            due = min(
                start_minutes + CHECKLIST_REPORT_DELAY_MINUTES, window_end - 1
            )
            if now_minutes < due:
                continue
        unmarked = row["total"] - row["marked"]
        if not unmarked and not row["issues"]:
            db.mark_checklist_reported(row["checklist_id"], row["schedule_id"])
            continue
        problem = []
        if unmarked:
            problem.append(f"не отмечено {unmarked} из {row['total']}")
        if row["issues"]:
            problem.append(f"проблем: {row['issues']}")
        names = ", ".join(esc(n) for n in sorted({item["name"] for item in group}))
        delivered = await notify_team(
            row["team_id"],
            f"📊 Итог чек-листа <b>{esc(row['title'])}</b> на "
            f"{scheduler.human_date(row['date'])}: {', '.join(problem)}.\n"
            f"Отвечали: {names}.",
            markup=kb.open_checklist(
                row["team_id"], row["checklist_id"],
                row["date"], row["assignment_id"],
            ),
            role=row["checklist_role"],
        )
        if delivered:
            db.mark_checklist_reported(row["checklist_id"], row["schedule_id"])
            sent += 1
    return sent


async def notify_checklist_failures() -> int:
    """Повторить предупреждения об отказах, которые не удалось доставить сразу."""
    if not sending_allowed():
        return 0
    now = datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE))
    rows = db.failed_checklist_sends(now.date().isoformat())
    sent = 0
    for row in rows:
        key = (row["checklist_id"], row["schedule_id"], row["tg_id"])
        if not db.claim_checklist_failure(*key):
            continue
        delivered = await notify_team(
            row["team_id"],
            f"⚠️ {esc(row['name'])} не получил чек-лист "
            f"«{esc(row['title'])}» на {scheduler.human_date(row['date'])} — "
            "отправка не удалась.\n"
            "Открой чек-лист и отправь вручную.",
            markup=kb.open_checklist(
                row["team_id"], row["checklist_id"],
                row["date"], row["assignment_id"],
            ),
            role=row["checklist_role"],
        )
        if delivered:
            sent += 1
        else:
            db.release_checklist_failure(*key)
    return sent


async def send_checklist_now(team_id: int, checklist, iso: str) -> tuple[int, int]:
    """Отправить чек-лист ответственным на дату вручную. (ушло, не ушло)."""
    rows = db.checklist_recipients(checklist["id"], iso)
    seen, sent, failed = set(), 0, 0
    for row in rows:
        if row["tg_id"] in seen:
            continue
        seen.add(row["tg_id"])
        role = db.role_by_key(team_id, row["assignment_role"])
        role_label = f"{role.emoji} {role.title}" if role else row["assignment_role"]
        text = (
            f"🔔 {esc(row['name'])}, чек-лист «{esc(checklist['title'])}» "
            f"на {scheduler.human_date(iso)}.\n"
            f"Служение: {esc(role_label)}. Отметь, что проверил."
        )
        try:
            await bot.send_message(
                row["tg_id"], text,
                reply_markup=kb.open_checklist(
                    team_id, checklist["id"], iso, row["assignment_id"]
                ),
            )
        except Exception as e:
            failed += 1
            log.warning("чек-лист не ушёл вручную %s: %s", row["name"], e)
            continue
        db.mark_checklist_sent(checklist["id"], row["schedule_id"], row["tg_id"])
        sent += 1
        await asyncio.sleep(0.05)
    return sent, failed


async def notify_checklist_issue(
    team_id: int, checklist, iso: str, schedule_id: int, item,
    actor_id: int, actor_name: str, aid: int = 0, had_issues: bool = False,
) -> bool:
    """Первый ⚠️ по чек-листу и дате — сразу кураторам, не дожидаясь эскалации."""
    if had_issues or not sending_allowed():
        return False
    if can_edit_checklist(team_id, checklist["role"], actor_id):
        return False
    delivered = await notify_team(
        team_id,
        f"⚠️ В чек-листе <b>{esc(checklist['title'])}</b> на "
        f"{scheduler.human_date(iso)} отмечена проблема: "
        f"{esc(item['text'])}.\nОтметил: {esc(actor_name)}.",
        markup=kb.open_checklist(team_id, checklist["id"], iso, aid),
        role=checklist["role"],
    )
    return delivered > 0


async def checklist_loop():
    while True:
        try:
            sent = await send_checklist_trackers()
            if sent:
                log.info("отправлено чек-листов: %s", sent)
            controlled = await send_checklist_controls()
            if controlled:
                log.info("чек-листы: напоминаний и сигналов — %s", controlled)
            reported = await send_checklist_reports()
            if reported:
                log.info("чек-листы: итогов после служения — %s", reported)
            failed_notices = await notify_checklist_failures()
            if failed_notices:
                log.info("чек-листы: предупреждений об отказах — %s", failed_notices)
        except Exception as e:
            log.exception("сбой в отправке чек-листов: %s", e)
        await asyncio.sleep(30)


async def heartbeat_loop():
    """Раз в минуту отмечаемся, что связь с Telegram жива.

    Внешний сторож смотрит на возраст файла: если бот залип на оборванном
    соединении и не может ни принять, ни отправить, сервис перезапустят.
    """
    global BOT_USERNAME
    while True:
        try:
            me = await bot.get_me()
            if not BOT_USERNAME:
                BOT_USERNAME = me.username
            HEARTBEAT.write_text(str(int(time.time())))
        except Exception as e:
            log.warning("сердцебиение не прошло: %s", e)
        await asyncio.sleep(60)


async def background_loop():
    """Напоминания (по всем командам разом) и автопилот."""
    while True:
        await asyncio.sleep(REMIND_CHECK_MINUTES * 60)
        try:
            await flush_deferred_questions()
            sent = await run_reminders()
            if sent:
                log.info("отправлено напоминаний: %s", sent)
        except Exception as e:
            log.exception("сбой в напоминаниях: %s", e)
        try:
            await auto.tick()
        except Exception as e:
            log.exception("сбой в автопилоте: %s", e)


# ---------- вход ----------

def person_checklist_buttons(tg_id: int) -> list:
    """Будущие служения человека, по которым есть чек-листы: (aid, дата, роль)."""
    today = date_cls.today().isoformat()
    seen, rows = set(), []
    for a in db.upcoming_assignments_for_tg(tg_id, today):
        if not a["has_checklists"]:
            continue
        key = (a["date"], a["role"])
        if key in seen:
            continue
        seen.add(key)
        role = db.role_by_key(a["team_id"], a["role"])
        rows.append((a["id"], a["date"], role.title if role else a["role"]))
    return rows


@dp.message(Command("start", "menu"))
async def cmd_start(message: Message, state: FSMContext, command: CommandObject = None):
    if message.chat.type in ("group", "supergroup"):
        await handle_group_start(message, command)
        return
    u = message.from_user
    row = db.link_person(u.id, u.username, u.first_name)
    if row:
        db.update_identity(row["id"], u.first_name, u.username)
    if db.is_editor(u.id):
        db.add_editor(u.id, u.first_name, u.username)  # имя могло измениться
    if has_console_access(u.id):
        await show_teams_screen(message, u.id)
        with_checklists = person_checklist_buttons(u.id)
        if with_checklists:
            await message.answer(
                "📋 Твои чек-листы на служения:",
                reply_markup=kb.person_checklists(with_checklists),
            )
        return
    if row:
        row = db.get_person(row["id"])
        names = ", ".join(
            role.title for role in (
                db.role_by_key(row["team_id"], s["role"]) for s in db.skills_of(row["id"])
            ) if role
        )
        with_checklists = person_checklist_buttons(u.id)
        await message.answer(
            f"Привет, {esc(row['name'])}! Я тебя записал.\n"
            f"Твои служения: {names or 'пока не назначены'}.\n\n"
            "Когда будет расписание — напишу и спрошу, сможешь ли ты.",
            reply_markup=kb.person_checklists(with_checklists) if with_checklists else None,
        )
    else:
        await message.answer(
            "Привет! Я бот расписаний медиа-служения.\n"
            "Тебя пока нет в списке — попроси куратора добавить."
        )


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
                if (a["role"] == poll["role"] and a["person_id"] == person["id"]
                        and a["status"] == "pending"):
                    db.put_assignment(sched["id"], a["role"], a["slot"], None, "vacant")
            if not _role_from_serving(sched["team_id"], poll["role"]):
                await _clear_stale_extras(sched, poll["person_id"])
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
        if sched and not db.pending_polls_for_role(sched["id"], poll["role"]):
            for slot in scheduler.open_slots(sched["id"], poll["role"]):
                await ask_next_replacement(sched["id"], poll["role"], slot)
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
    db.set_assignment_status(a["id"], "declined")
    db.add_decline(a["schedule_id"], a["person_id"], a["role"])
    db.add_signal("decline", a["person_id"], a["role"], a["date"])
    db.forget_deferred_question(a["id"])
    db.put_assignment(a["schedule_id"], a["role"], a["slot"], None, "vacant")
    poll = db.poll_for(a["schedule_id"], a["role"], a["person_id"])
    if poll and poll["status"] == "pending":
        db.set_poll_status(poll["id"], "no")
        await _delete_poll_messages(poll)
    sched = db.get_schedule_by_id(a["schedule_id"])
    if sched and not _role_from_serving(sched["team_id"], a["role"]):
        await _clear_stale_extras(sched, a["person_id"])
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    human = scheduler.human_date(a["date"])
    await message.answer(f"Понял, {human} тебя не ставим на «{title}».")
    await notify_team(
        a["team_id"],
        f"❌ {esc(a['name'])} отметил, что не может «{title}» на {human}.",
        role=a["role"],
    )
    await ask_next_replacement(a["schedule_id"], a["role"], a["slot"])


@dp.message(F.chat.type == "private", F.text == CANT_SERVE)
async def on_cant_serve(message: Message):
    async with _answer_lock:
        await _handle_cant_serve(message)


@dp.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    if not has_console_access(cb.from_user.id):
        return
    await state.set_state(None)  # цель отмены TeamForm — не оставлять висящее ожидание текста
    await show_teams_screen(cb, cb.from_user.id)
    await cb.answer()


@dp.callback_query(F.data == "pub")
async def cb_publications(cb: CallbackQuery):
    uid = cb.from_user.id
    if not can_publish(uid):
        await cb.answer()
        return
    await cb.message.edit_text(
        "<b>📢 Публикации</b>\n\nПосты с трансляциями в Telegram и MAX.",
        reply_markup=kb.publications_menu(is_superadmin(uid)),
    )
    await cb.answer()


@dp.callback_query(F.data == "howto")
async def cb_howto(cb: CallbackQuery):
    if not has_console_access(cb.from_user.id):
        return
    await cb.message.edit_text(
        HOWTO,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]),
    )
    await cb.answer()


@dp.callback_query(F.data == "learn")
async def cb_learn(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.message.edit_text(learned_text(team_id), reply_markup=kb.learned_menu(team_id))
    await cb.answer()


@dp.callback_query(F.data.startswith("learn:forget"))
async def cb_forget(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    if cb.data.endswith(":yes"):
        db.clear_signals(team_id)
        await cb.message.edit_text(learned_text(team_id), reply_markup=kb.learned_menu(team_id))
        await cb.answer("Забыл. Составляю с чистого листа.")
        return
    await cb.message.edit_text(
        "Точно забыть все правки, на которых я учился?\n"
        "Расписания и люди останутся, сотрутся только предпочтения.",
        reply_markup=kb.forget_confirm(),
    )
    await cb.answer()


def learned_text(team_id: int) -> str:
    """Что бот вынес из правок оператора — человеческим языком."""
    summary = scheduler.learned_summary(team_id)
    recent = db.recent_schedules(team_id, 5, "2100-01-01")
    since = recent[-1]["date"] if recent else date_cls.today().isoformat()
    edits = db.manual_edits_count(team_id, since)

    head = "<b>🧠 Чему я научился</b>\n\n"
    if recent:
        head += (
            f"За последние {len(recent)} расписаний ты менял мой выбор "
            f"<b>{edits}</b> раз(а).\n"
            + ("Похоже, попадаю 🙂\n" if edits == 0 else "Учитываю это дальше.\n")
        )
    if not summary:
        return head + (
            "\nПока предпочтений нет. Меняй людей кнопкой «✏️ Заменить» — "
            "я запомню, кого ты ставишь на какое служение, и в следующий раз "
            "поставлю сам."
        )

    lines = [head]
    for role, rows in summary:
        lines.append(f"\n{role.emoji} <b>{role.title}</b>")
        for name, score, times in rows[:5]:
            if score > 0:
                why = f"ставишь сюда сам ({times})" if times else "подтверждает и служит"
                lines.append(f"   ✅ {esc(name)} — {why}")
            else:
                why = f"убирал отсюда ({times})" if times else "часто отказывается"
                lines.append(f"   ⛔ {esc(name)} — {why}")
    hints = scheduler.promotion_hints(team_id)
    if hints:
        lines.append("\n<b>Может, перевести в основные?</b>")
        for role, name, times in hints:
            lines.append(
                f"   {role.emoji} {esc(name)} — ставил его на «{role.title}» {times} раз, "
                "но там он записан как подмена, поэтому сам я его не поставлю, "
                "пока свободны основные."
            )
    lines.append(
        "\n<i>Свежие правки весят больше старых: через "
        f"{int(LEARN_HALF_LIFE_DAYS)} дней вес падает вдвое.</i>"
    )
    return "\n".join(lines)


# ---------- команда ----------

@dp.callback_query(F.data == "list")
async def cb_list(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    if not db.all_people(team_id):
        await cb.message.edit_text(
            "Список пуст. Люди подтягиваются сами из привязанной группы (см. «🔗 Привязка "
            "группы» в карточке команды), либо добавь вручную кнопкой ниже.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [kb.btn("➕ Добавить человека", "add")],
                [kb.back(f"tm:{team_id}:cat:team")],
            ]),
        )
        await cb.answer()
        return
    await cb.message.edit_text(ROSTER_TEXT, reply_markup=roster_kb(team_id, cb.from_user.id))
    await cb.answer()


def roster_kb(team_id: int, user_id: int) -> InlineKeyboardMarkup:
    return kb.roster(team_id, full=can_manage(team_id, user_id))


def person_kb(person_id: int, team_id: int, user_id: int) -> InlineKeyboardMarkup:
    """Карточка человека: куратору роли — только переключатели его ролей."""
    return kb.person(person_id, team_id, role_scope(team_id, user_id))


def person_text(person_id: int) -> str:
    p = db.get_person(person_id)
    status = "" if p["active"] else "\n🚫 Временно не ставим в расписание."
    month, total = db.person_points(person_id, date_cls.today().isoformat())
    return (
        f"<b>{esc(kb.label(p))}</b>\n<code>{p['tg_id'] or 'нет tg id'}</code>{status}\n\n"
        f"⭐ Баллы: <b>{month}</b> за месяц · {total} всего\n\n"
        "Жми на служение, чтобы переключить: <b>—</b> → <b>основное</b> → "
        "<b>подмена</b> → <b>—</b>\n"
        "<i>Основное — из них и составляется расписание. Подмена — крайняя мера: "
        "выходит, только когда все основные заняты или отказались.</i>"
    )


@dp.callback_query(F.data.startswith("pp:"))
async def cb_person(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
    p = db.get_person(pid)
    if not p or not can_view(p["team_id"], cb.from_user.id):
        return
    # цель отмены RenamePerson — сбросить, иначе зависшее ожидание текста
    # перехватит следующее не связанное с формой сообщение
    await state.set_state(None)
    await cb.message.edit_text(
        person_text(pid), reply_markup=person_kb(pid, p["team_id"], cb.from_user.id)
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("sk:"))
async def cb_skill(cb: CallbackQuery):
    _, pid, role_key = cb.data.split(":")
    pid = int(pid)
    p = db.get_person(pid)
    if not p or not can_manage_role(p["team_id"], role_key, cb.from_user.id):
        return
    st = kb.skill_state(pid, role_key)
    if st is None:
        db.set_skill(pid, role_key, True)
        note = "основное"
    elif st is True:
        db.set_skill(pid, role_key, False)
        note = "подмена"
    else:
        db.drop_skill(pid, role_key)
        note = "убрал"
    await cb.message.edit_reply_markup(reply_markup=person_kb(pid, p["team_id"], cb.from_user.id))
    role = db.role_by_key(p["team_id"], role_key)
    await cb.answer(f"{role.title if role else role_key}: {note}")


@dp.callback_query(F.data.startswith("tg:"))
async def cb_toggle_active(cb: CallbackQuery):
    pid = int(cb.data.split(":")[1])
    person = db.get_person(pid)
    if not person or not can_manage(person["team_id"], cb.from_user.id):
        return
    db.set_active(pid, not person["active"])
    await cb.message.edit_text(person_text(pid), reply_markup=kb.person(pid, person["team_id"]))
    await cb.answer("Вернул в расписание" if not person["active"] else "Убрал из расписания")


@dp.callback_query(F.data == "sync")
async def cb_sync(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.answer("Спрашиваю Telegram…")
    updated = 0
    for p in db.all_people(team_id):
        if not p["tg_id"]:
            continue
        try:
            chat = await bot.get_chat(p["tg_id"])
        except Exception:
            continue
        db.update_identity(p["id"], chat.first_name or chat.title, chat.username)
        updated += 1
    await cb.message.edit_text(
        f"{ROSTER_TEXT}\n\nОбновил: {updated} чел. Остальные подтянутся, "
        "когда нажмут «Старт».",
        reply_markup=kb.roster(team_id),
    )


# ---------- добавление человека вручную ----------

class AddPerson(StatesGroup):
    waiting = State()


@dp.callback_query(F.data == "add")
async def cb_add(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await state.set_state(AddPerson.waiting)
    await state.update_data(team_id=team_id)
    await cb.message.edit_text(ADD_HELP, reply_markup=kb.cancel_add())
    await cb.answer()


@dp.callback_query(F.data == "add:cancel")
async def cb_add_cancel(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    await state.clear()
    if team_id is not None and can_view(team_id, cb.from_user.id):
        await state.update_data(team_id=team_id)
    else:
        team_id = await require_team(cb, state, role_curator_ok=True)
        if team_id is None:
            return
    await cb.message.edit_text(ROSTER_TEXT, reply_markup=roster_kb(team_id, cb.from_user.id))
    await cb.answer("Отменил")


def _from_forward(message: Message):
    """Достать человека из пересланного сообщения."""
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None, None, None
    user = getattr(origin, "sender_user", None)
    if user:                                   # обычная пересылка
        return user.id, user.username, user.first_name
    hidden = getattr(origin, "sender_user_name", None)
    if hidden:                                 # человек скрыл ссылку на профиль
        return None, None, hidden
    return None, None, None


@dp.message(AddPerson.waiting)
async def on_add_input(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id = data.get("team_id")
    if team_id is None or not can_view(team_id, message.from_user.id):
        await state.clear()
        return
    tg_id, username, name = _from_forward(message)

    if tg_id is None and username is None and name is None:
        text = (message.text or "").strip()
        if not text:
            await message.answer("Не понял. Перешли сообщение или пришли @ник, id или имя.")
            return
        if text.lstrip("-").isdigit():
            tg_id = int(text)
        elif text.startswith("@"):
            username = text[1:]
        else:
            name = text

    # не заводим второго такого же
    if tg_id:
        existing = db.get_person_by_tg_id(tg_id)
        if existing:
            await state.clear()
            await state.update_data(team_id=team_id)
            if existing["team_id"] == team_id:
                await message.answer(
                    f"{esc(existing['name'])} уже в команде.",
                    reply_markup=person_kb(existing["id"], team_id, message.from_user.id),
                )
            else:
                await message.answer("Этот telegram-аккаунт уже состоит в другой команде.")
            return
    if username:
        for p in db.all_people(team_id):
            if (p["username"] or "").lower() == username.lower():
                await state.clear()
                await state.update_data(team_id=team_id)
                await message.answer(
                    f"{esc(p['name'])} уже в команде.",
                    reply_markup=person_kb(p["id"], team_id, message.from_user.id),
                )
                return

    if tg_id:
        pid = db.add_person_by_tg_id(team_id, tg_id)
        if not name or not username:
            try:
                chat = await bot.get_chat(tg_id)
                name = name or chat.first_name or chat.title
                username = username or chat.username
            except Exception:
                pass
        db.update_identity(pid, name, username)
    else:
        pid = db.add_person(team_id, name or f"@{username}", username, [])

    await state.clear()
    await state.update_data(team_id=team_id)
    p = db.get_person(pid)
    hint = ""
    if not p["tg_id"]:
        hint = (
            "\n\n⚠️ Telegram id пока нет — писать ему я не смогу, "
            "пока он не нажмёт «Старт» у бота."
        )
    await message.answer(
        f"Добавил: <b>{esc(p['name'])}</b>{hint}\n\nТеперь отметь служения.",
        reply_markup=person_kb(pid, team_id, message.from_user.id),
    )


@dp.callback_query(F.data.startswith("del:"))
async def cb_delete_person(cb: CallbackQuery):
    parts = cb.data.split(":")
    pid = int(parts[1])
    p = db.get_person(pid)
    if not p or not can_manage(p["team_id"], cb.from_user.id):
        return
    if len(parts) > 2 and parts[2] == "yes":
        db.delete_person(pid)
        await cb.message.edit_text(ROSTER_TEXT, reply_markup=kb.roster(p["team_id"]))
        await cb.answer(f"{p['name']} удалён")
        return
    await cb.message.edit_text(
        f"Удалить <b>{esc(p['name'])}</b> из команды?\n\n"
        "Он исчезнет из будущих расписаний вместе со своими служениями.\n"
        "<i>Если это временно — лучше «🚫 Выключить», тогда история сохранится.</i>",
        reply_markup=kb.delete_confirm(pid),
    )
    await cb.answer()


# ---------- расписания ----------

@dp.callback_query(F.data == "sched")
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


@dp.callback_query(F.data.startswith("sc:"))
async def cb_card(cb: CallbackQuery, state: FSMContext):
    team_id, iso = await require_schedule_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    await show_card(cb, team_id, iso)
    await cb.answer()


@dp.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    iso = cb.data.split(":", 1)[1]
    existed = db.get_schedule(team_id, iso) is not None
    scheduler.build_draft(team_id, iso, keep_confirmed=True)
    await show_card(cb, team_id, iso)
    await cb.answer("Пересобрал, подтверждённых не трогал" if existed else "Собрал")


@dp.callback_query(F.data.startswith("as:"))
async def cb_ask_all(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    iso = cb.data.split(":", 1)[1]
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


@dp.callback_query(F.data.startswith("rm:"))
async def cb_remind(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    iso = cb.data.split(":", 1)[1]
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    sent = await run_reminders(s["id"])
    await cb.answer(
        f"Напомнил {sent} чел." if sent
        else f"Некому: ждём {REMIND_AFTER_HOURS:g} ч. после вопроса или лимит исчерпан.",
        show_alert=not sent,
    )


@dp.callback_query(F.data.startswith("pb:"))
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
    text = scheduler.render(s["id"], draft=False)
    chat = db.get_setting(team_id, "publish_chat")
    await cb.message.answer(text, parse_mode=None)
    if not chat:
        db.set_schedule_status(s["id"], "published")
        await cb.answer("Чат не задан — скопируй текст выше")
        return
    try:
        await bot.send_message(chat, text, parse_mode=None, **publish_kwargs(team_id))
    except Exception as e:
        # статус не трогаем: расписание не опубликовано, кнопка должна остаться
        await cb.answer(f"В чат не ушло: {e}", show_alert=True)
        return
    db.set_schedule_status(s["id"], "published")
    await cb.answer("Отправил в чат")


@dp.callback_query(F.data.startswith("dl:"))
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


# ---------- ручная замена ----------

@dp.callback_query(F.data.startswith("ch:"))
async def cb_change(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    iso = cb.data.split(":", 1)[1]
    if not await need_schedule(cb, team_id, iso):
        return
    # цель отмены TextRoleForm — сбросить, иначе зависшее ожидание текста
    # перехватит следующее не связанное с формой сообщение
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


@dp.callback_query(F.data.startswith("cs:"))
async def cb_change_slot(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    _, iso, role_key, slot = cb.data.split(":")
    if not await require_role(cb, team_id, role_key):
        return
    s = await need_schedule(cb, team_id, iso)
    if not s:
        return
    role = db.role_by_key(team_id, role_key)
    if role and role.text_input:
        await state.set_state(TextRoleForm.waiting)
        await state.update_data(team_id=team_id, iso=iso, role_key=role_key, slot=int(slot))
        current = next(
            (a["text_value"] for a in db.assignments_of(s["id"])
             if a["role"] == role_key and a["slot"] == int(slot)),
            None,
        )
        now = f"\nСейчас: {esc(current)}" if current else ""
        await cb.message.edit_text(
            f"<b>{esc(role.title)}</b> на {scheduler.human_date(iso)}\n"
            f"Пришли текстом, кого поставить (например, имя лидера группы).{now}",
            reply_markup=kb.cancel_to(f"ch:{iso}"),
        )
        await cb.answer()
        return
    busy = db.busy_people(s["id"])
    # тот, кто уже стоит в ДРУГОМ слоте этой же роли, не должен предлагаться
    # сюда — иначе для pick_from_serving-ролей ("уборка") можно случайно
    # посадить одного и того же человека сразу в оба слота
    same_role_others = {
        a["person_id"] for a in db.assignments_of(s["id"])
        if a["role"] == role_key and a["slot"] != int(slot) and a["person_id"]
    }
    declined = db.declined_people(s["id"], role_key) | same_role_others
    candidates = scheduler.rank_candidates(team_id, role_key, iso, busy, declined)
    role = db.role_by_key(team_id, role_key)
    title = esc(role.title if role else role_key)
    from_serving = bool(role and role.pick_from_serving)
    head = f"<b>{title}</b> на {scheduler.human_date(iso)}\n"
    if candidates:
        body = "Кого поставить? Я сразу спрошу его.\n<i>* — подмена</i>"
    else:
        skilled = [p for p in db.people_for_role(team_id, role_key) if p["id"] not in declined]
        if from_serving:
            # эта роль набирается только из уже занятых — пусто либо потому,
            # что умеющих вообще нет, либо потому, что в этот день никто из
            # умеющих ещё не занят другим служением
            free_skilled = [p for p in skilled if p["id"] not in busy]
            if skilled and free_skilled:
                names = ", ".join(esc(p["name"]) for p in free_skilled)
                body = (
                    f"«{title}» даю только тем, кто и так уже занят другим служением "
                    f"в этот день — а {names} пока ничем не заняты. Сначала поставь "
                    "их на другое служение, потом сюда."
                )
            elif skilled:
                body = (
                    f"Умеющие «{title}» есть, но в этот день ещё никто из них не "
                    "занят другим служением — сначала распредели остальные роли."
                )
            else:
                body = f"Пока никто не отмечен как умеющий «{title}» — отметь в «👥 Люди»."
        else:
            busy_skilled = [p for p in skilled if p["id"] in busy]
            if busy_skilled:
                names = ", ".join(esc(p["name"]) for p in busy_skilled)
                body = (
                    f"Умеют «{title}», но в этот день уже заняты другим служением: {names}.\n"
                    "Чтобы освободить кого-то — сними его с того служения, потом вернись сюда."
                )
            else:
                body = f"Пока никто не отмечен как умеющий «{title}» — отметь в «👥 Люди»."
    await cb.message.edit_text(head + body, reply_markup=kb.candidates_menu(iso, role_key, int(slot), candidates))
    await cb.answer()


@dp.callback_query(F.data.startswith("cp:"))
async def cb_change_person(cb: CallbackQuery, state: FSMContext):
    async with _answer_lock:
        await _apply_change_person(cb, state)


async def _apply_change_person(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state, role_curator_ok=True)
    if team_id is None:
        return
    _, iso, role_key, slot, pid = cb.data.split(":")
    if not await require_role(cb, team_id, role_key):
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
    was = next(
        (a["person_id"] for a in db.assignments_of(s["id"])
         if a["role"] == role_key and a["slot"] == slot),
        None,
    )
    # запоминаем правку: кого оператор снял и кого поставил вместо
    if was and was != pid:
        db.add_signal("manual_remove", was, role_key, iso)
    if pid == 0:
        db.put_assignment(s["id"], role_key, slot, None, "vacant")
        if was and not _role_from_serving(team_id, role_key):
            await _clear_stale_extras(s, was)
        await show_card(cb, team_id, iso)
        await cb.answer("Оставил пустым")
        return
    if was != pid:
        db.add_signal("manual_add", pid, role_key, iso)
    # ручной выбор куратора фиксируем как бронь, иначе его перебьёт первый ответивший
    db.put_assignment(s["id"], role_key, slot, pid, "pending", reserved=True)
    if was and was != pid and not _role_from_serving(team_id, role_key):
        await _clear_stale_extras(s, was)
    a = next(
        x for x in db.assignments_of(s["id"])
        if x["role"] == role_key and x["slot"] == slot
    )
    await _close_person_poll(s["id"], role_key, pid)
    ok = await ask_person(a["id"])
    await _close_role_polls_if_staffed(s["id"], role_key)
    await show_card(cb, team_id, iso)
    await cb.answer("Поставил и спросил" if ok else "Поставил, но написать не смог")


# ---------- бронь места ----------

def reservation_candidates(team_id: int, iso: str, role_key: str, slot: int) -> list:
    s = db.get_schedule(team_id, iso)
    rows = db.assignments_of(s["id"]) if s else []
    others = [a for a in rows if (a["role"], a["slot"]) != (role_key, slot)]
    normal_roles = {r.key for r in db.roles_for_team(team_id) if not r.pick_from_serving}
    busy = {a["person_id"] for a in others
            if a["person_id"] and a["status"] in {"pending", "confirmed"}
            and a["role"] in normal_roles}
    same_role = {a["person_id"] for a in others if a["role"] == role_key and a["person_id"]}
    declined = db.declined_people(s["id"]) if s else set()
    return scheduler.rank_candidates(team_id, role_key, iso, busy, declined | same_role)


@dp.callback_query(F.data.startswith("br:") | F.data.startswith("bs:") | F.data.startswith("bp:"))
async def cb_reservation(cb: CallbackQuery, state: FSMContext):
    async with _answer_lock:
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
    if not role or role.text_input or not 0 <= slot < role.slots:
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
    current = next((a for a in db.assignments_of(s["id"])
                    if a["role"] == role_key and a["slot"] == slot), None) if s else None
    if not pid:
        if current and current["reserved"]:
            db.put_assignment(s["id"], role_key, slot, None, "vacant")
            if (current["person_id"]
                    and not _role_from_serving(team_id, role_key)):
                await _clear_stale_extras(s, current["person_id"])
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
    db.put_assignment(sid, role_key, slot, pid, status, reserved=True)
    if (current and current["person_id"] and current["person_id"] != pid
            and not _role_from_serving(team_id, role_key)):
        await _clear_stale_extras(db.get_schedule_by_id(sid), current["person_id"])
    await _close_person_poll(sid, role_key, pid)
    if s and s["status"] not in {"draft", "reserved"} and status == "pending":
        a = next(a for a in db.assignments_of(sid) if a["role"] == role_key and a["slot"] == slot)
        await ask_person(a["id"])
    await _close_role_polls_if_staffed(sid, role_key)
    await show_card(cb, team_id, iso)
    await cb.answer("Место забронировано")


# ---------- автопилот ----------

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
        + ("опубликую сам." if db.get_flag(team_id, "auto_publish") else "спрошу тебя, публиковать ли."),
    ]
    if missing:
        lines.append(
            f"⚠️ Нет времени начала: {', '.join(missing)}. "
            "Для этих дней считаю от полуночи."
        )
    lines.append("\nНажимай на строки, чтобы менять.")
    return "\n".join(lines)


@dp.callback_query(F.data == "auto")
async def cb_auto(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
    await cb.answer()


@dp.callback_query(F.data.startswith("a:"))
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
        if new and not db.get_setting(team_id, "publish_chat"):
            await cb.answer("Сначала задай чат для публикации", show_alert=True)
            return
        db.set_setting(team_id, "auto_publish", 1 if new else 0)
        await cb.message.edit_text(auto_text(team_id), reply_markup=kb.auto_menu(team_id))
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


# ---------- привязка группы (кнопкой) и пассивный сбор ростера ----------

async def ensure_bot_username() -> Optional[str]:
    """BOT_USERNAME обычно заполняется при старте (main()) или в heartbeat_loop,
    но если сеть в тот момент подглючила, к моменту показа кнопки его может ещё
    не быть — тогда ссылка получилась бы битой (t.me/?startgroup=...) и Telegram
    просто ответит общей ошибкой на клике. Короткая (5 с) попытка здесь дешевле,
    чем ловить это потом по жалобе «кнопка не работает»."""
    global BOT_USERNAME
    if BOT_USERNAME:
        return BOT_USERNAME
    try:
        me = await asyncio.wait_for(bot.get_me(), timeout=5)
        BOT_USERNAME = me.username
    except Exception as e:
        log.warning("не смог получить username бота для диплинка: %s", e)
    return BOT_USERNAME or None


def group_link_url(kind: str, team_id: int, username: str) -> str:
    """Диплинк ?startgroup=... — тап открывает выбор чата и сам добавляет бота в него.

    Telegram присылает боту в этот чат «/start <payload>» сразу после добавления —
    это ловит cmd_start/handle_group_start. Но если бот в этой группе уже состоял
    (с прошлой попытки), повторное «добавление» через диплинк ничего не шлёт —
    поэтому есть и второй, независимый путь: PENDING_GROUP_LINK + my_chat_member
    ниже, который срабатывает на любое изменение статуса бота в группе, включая
    просто повышение до администратора."""
    return f"https://t.me/{username}?startgroup={kind}_{team_id}"


# user_id суперадмина/куратора -> (kind, team_id), выставляется в момент показа
# кнопки привязки, довязывается при первом же my_chat_member-событии от этого юзера
PENDING_GROUP_LINK: dict = {}

# user_id -> (team_id, chat_id, chat_title) — группа-форум привязана как publish_chat,
# ждём, чтобы админ написал в нужной теме, тогда узнаем её thread_id
PENDING_TOPIC_PICK: dict = {}

# user_id -> (team_id, chat_id, chat_title, thread_id) — тема поймана, ждём от
# админа название для неё (обычным текстом в личке)
PENDING_TOPIC_NAME: dict = {}


def _complete_group_link(kind: str, team_id: int, chat_id: int, chat_title: Optional[str]) -> str:
    team = db.get_team(team_id)
    if not team:
        return ""
    if kind == "link":
        db.set_team_group(team_id, chat_id, chat_title)
        if not db.get_setting(team_id, "publish_chat"):
            db.set_setting(team_id, "publish_chat", chat_id)
            db.set_setting(team_id, "publish_chat_title", chat_title or "")
            db.set_setting(team_id, "publish_thread_id", "")
            db.set_setting(team_id, "publish_thread_title", "")
        return (
            f"Готово: группа «{esc(chat_title or chat_id)}» привязана к команде "
            f"«{esc(team['name'])}». Как только сделаешь меня там администратором "
            "(если ещё нет) — начну собирать людей."
        )
    db.set_setting(team_id, "publish_chat", chat_id)
    db.set_setting(team_id, "publish_chat_title", chat_title or str(chat_id))
    db.set_setting(team_id, "publish_thread_id", "")
    db.set_setting(team_id, "publish_thread_title", "")
    return f"Готово: расписание «{esc(team['name'])}» буду публиковать сюда."


async def _finish_group_pending(
    actor_id: int, kind: str, team_id: int, chat_id: int, chat_title: Optional[str], is_forum: bool
):
    """Общий финал и для диплинка, и для my_chat_member (см. ниже).

    Если это публикация (kind == "pub") в группу с темами — не завершаем сразу:
    список тем бот получить не может (Bot API такого не даёт), поэтому просто
    ждём, чтобы админ сам написал в нужной теме — так и узнаем её thread_id."""
    if kind == "pub" and is_forum:
        PENDING_GROUP_LINK.pop(actor_id, None)
        PENDING_TOPIC_PICK[actor_id] = (team_id, chat_id, chat_title)
        try:
            await bot.send_message(
                actor_id,
                "Это группа с темами (форум) — список тем я получить не могу, но узнаю "
                "нужную сам: напиши (или перешли) любое сообщение прямо в той теме, "
                "куда публиковать расписание.",
            )
        except Exception as e:
            log.warning("не отправил запрос темы %s: %s", actor_id, e)
        return
    text = _complete_group_link(kind, team_id, chat_id, chat_title)
    PENDING_GROUP_LINK.pop(actor_id, None)
    if text:
        try:
            await bot.send_message(actor_id, text)
        except Exception as e:
            log.warning("не отправил подтверждение привязки группы %s: %s", actor_id, e)


async def handle_group_start(message: Message, command: Optional[CommandObject]):
    """Обработка автосообщения «/start <payload>», которое Telegram шлёт в группу
    сразу после того, как её добавили по диплинку (see group_link_url)."""
    args = (command.args if command else "") or ""
    if not args:
        return
    kind, _, raw_id = args.partition("_")
    if kind not in ("link", "pub") or not raw_id.isdigit():
        return
    team_id = int(raw_id)
    if not db.get_team(team_id) or not can_manage(team_id, message.from_user.id):
        return
    await _finish_group_pending(
        message.from_user.id, kind, team_id, message.chat.id, message.chat.title,
        bool(getattr(message.chat, "is_forum", False)),
    )


@dp.my_chat_member()
async def on_bot_membership_changed(event):
    """Резервный путь привязки: срабатывает на любое изменение статуса бота в
    группе (добавили, повысили до админа) — в том числе когда бот уже состоял
    в группе и обычное «добавление» через диплинк не генерирует событий.

    Для канала запоминаем id: туда уходят посты с трансляциями."""
    if event.chat.type == "channel":
        status = event.new_chat_member.status
        actor = event.from_user
        if status in ("administrator", "creator"):
            # Настраивать канал публикации может только суперадмин: иначе любой
            # человек, добавив бота в свой канал, увёл бы туда все посты.
            if not actor or not is_superadmin(actor.id):
                log.warning(
                    "канал %s добавлен не суперадмином (%s) — не сохраняю",
                    event.chat.id, getattr(actor, "id", None),
                )
                return
            db.set_app_setting("tg_post_chat_id", event.chat.id)
            db.set_app_setting("tg_post_chat_title", event.chat.title or str(event.chat.id))
            try:
                await bot.send_message(
                    actor.id,
                    f"Telegram-канал «{esc(event.chat.title or event.chat.id)}» сохранён: "
                    "буду публиковать туда посты с трансляциями.",
                )
            except Exception as e:
                log.warning("не отправил подтверждение по каналу: %s", e)
        elif status in ("left", "kicked"):
            if db.get_app_setting("tg_post_chat_id") == str(event.chat.id):
                db.set_app_setting("tg_post_chat_id", "")
                db.set_app_setting("tg_post_chat_title", "")
        return
    if event.chat.type not in ("group", "supergroup"):
        return
    if event.new_chat_member.status not in ("member", "administrator", "creator"):
        return
    actor = event.from_user
    if not actor or actor.id not in PENDING_GROUP_LINK:
        return
    kind, team_id = PENDING_GROUP_LINK[actor.id]
    await _finish_group_pending(
        actor.id, kind, team_id, event.chat.id, event.chat.title,
        bool(getattr(event.chat, "is_forum", False)),
    )


@dp.message(F.chat.type.in_({"group", "supergroup"}), F.new_chat_members)
async def on_group_join(message: Message):
    team = db.team_by_group(message.chat.id)
    if not team:
        return
    for u in message.new_chat_members:
        if u.is_bot:
            continue
        db.upsert_passive_person(team["id"], u.id, u.username, u.first_name)


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    """Пассивный сбор ростера + (если ждём) распознавание темы для публикации."""
    if message.from_user:
        pending = PENDING_TOPIC_PICK.get(message.from_user.id)
        if pending and pending[1] == message.chat.id:
            team_id, chat_id, chat_title = pending
            PENDING_TOPIC_PICK.pop(message.from_user.id, None)
            PENDING_TOPIC_NAME[message.from_user.id] = (
                team_id, chat_id, chat_title, message.message_thread_id
            )
            try:
                await bot.send_message(
                    message.from_user.id,
                    "Понял, эту тему запомнил. Как её назвать в настройках? "
                    "Пришли короткое название текстом (например «Трансляция»).",
                )
            except Exception as e:
                log.warning("не отправил запрос названия темы %s: %s", message.from_user.id, e)

    team = db.team_by_group(message.chat.id)
    if not team or not message.from_user or message.from_user.is_bot:
        return
    db.upsert_passive_person(
        team["id"], message.from_user.id, message.from_user.username, message.from_user.first_name
    )


# ---------- команды: создание, роли, куратор ----------

class TeamForm(StatesGroup):
    waiting_name = State()


class RoleForm(StatesGroup):
    waiting = State()


class TextRoleForm(StatesGroup):
    waiting = State()


class CuratorForm(StatesGroup):
    waiting = State()


class RoleCuratorForm(StatesGroup):
    waiting = State()


class ChecklistForm(StatesGroup):
    waiting_title = State()
    waiting_item = State()
    waiting_item_edit = State()
    waiting_time = State()
    waiting_before = State()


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
    times = db.service_start_times(team["id"])
    start = ", ".join(
        f"{kb.WEEKDAYS[weekday]} {value}" for weekday, value in sorted(times.items())
    ) or "не задано"
    return (
        f"<b>{esc(team['name'])}</b>\n\n"
        f"Группа: {group}\nКуратор: {curator}\n"
        f"Начало служения: {start}"
    )


def points_text(team_id: int) -> str:
    today = date_cls.today()
    iso = today.isoformat()
    month = db.month_points(team_id, iso)
    total = db.total_points(team_id)
    people = sorted(
        db.all_people(team_id),
        key=lambda p: (-month.get(p["id"], 0), -total.get(p["id"], 0), p["name"].lower()),
    )
    lines = [f"<b>⭐ Баллы за {MONTHS_NOM[today.month - 1]}</b>", ""]
    for n, p in enumerate(people, start=1):
        mark = "" if p["active"] else "🚫 "
        lines.append(
            f"{n}. {mark}{esc(kb.label(p))} — <b>{month.get(p['id'], 0)}</b>"
            f" <i>(всего {total.get(p['id'], 0)})</i>"
        )
    lines += [
        "",
        "Одно служение — один балл. Чем больше баллов за месяц, тем реже "
        "ставлю в расписание до конца месяца; если больше некого — поставлю.",
    ]
    return "\n".join(lines)


def service_time_view(team_id: int) -> tuple:
    times = db.service_start_times(team_id)
    days = db.service_days(team_id)
    lines = [
        "<b>Начало служения по дням</b>",
        "Нажми на день, чтобы задать время.",
        "",
    ]
    for weekday in range(7):
        value = times.get(weekday, "—")
        marker = " •" if weekday in days else ""
        lines.append(f"{kb.WEEKDAYS[weekday]}: {value}{marker}")
    lines += [
        "",
        "• — дни служений из автопилота. От этого времени автопилот считает "
        "публикацию, а чек-листы — правило «за N минут».",
    ]
    return "\n".join(lines), kb.service_time_menu(team_id, times, days)


@dp.callback_query(F.data == "team_add")
async def cb_team_add(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        return
    await state.set_state(TeamForm.waiting_name)
    await cb.message.edit_text(
        "<b>Новая команда</b>\n\nКак назвать? Например «Молодёжное служение».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.btn("Отмена", "menu")]]),
    )
    await cb.answer()


@dp.message(TeamForm.waiting_name)
async def on_team_name(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("Пусто. Пришли название текстом.")
        return
    team_id = db.create_team(name)
    for role in DEFAULT_ROLES:
        db.add_role(
            team_id, role.emoji, role.title, role.slots, role.plural,
            key=role.key, text_input=role.text_input,
        )
    await state.clear()
    await state.update_data(team_id=team_id)
    await message.answer(
        f"Команда «{esc(name)}» создана — начал с типового набора ролей, поправь под "
        "себя в «⚙️ Роли».\n\nДальше — «🔗 Привязка группы», чтобы собрать людей.",
        reply_markup=kb.team_card(team_id),
    )


@dp.callback_query(F.data.startswith("tm:"))
async def cb_team(cb: CallbackQuery, state: FSMContext):
    # эти экраны — обычные цели кнопки «Отмена» из форм ролей/куратора (см.
    # role_form_cancel/curator_form_cancel): без сброса состояния зависшее
    # ожидание текста продолжало бы перехватывать следующее сообщение
    # пользователя, даже никак не связанное с формой
    await state.set_state(None)
    parts = cb.data.split(":")
    team_id = int(parts[1])
    action = parts[2] if len(parts) > 2 else None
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
            return
        team = db.get_team(team_id)
        if not team:
            await cb.answer("Команда уже удалена", show_alert=True)
            await show_teams_screen(cb, uid)
            return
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
        if not can_view(team_id, uid):
            return
        full = role_scope(team_id, uid) is None
        if arg == "work":
            text = "<b>📅 Служения</b>\n\nРасписания, чек-листы и баллы."
            markup = kb.team_work_menu(team_id)
        elif arg == "team":
            text = "<b>👥 Команда</b>\n\nЛюди, роли и кураторы."
            markup = kb.team_people_menu(team_id, is_superadmin(uid), full)
        elif arg == "auto" and full:
            text = "<b>🤖 Автопилот</b>\n\nСборка и публикация расписаний без тебя."
            markup = kb.team_auto_menu(team_id)
        elif arg == "settings" and full:
            text = "<b>⚙️ Настройки команды</b>\n\nГруппа и удаление команды."
            markup = kb.team_settings_menu(team_id, is_superadmin(uid))
        else:
            await cb.answer("Раздел недоступен", show_alert=True)
            return
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer()
        return

    if action == "points":
        if not can_view(team_id, cb.from_user.id):
            return
        await cb.message.edit_text(
            points_text(team_id),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[kb.back(f"tm:{team_id}:cat:work")]]
            ),
        )
        await cb.answer()
        return

    if action in ("rcur", "rcur_role", "rcur_add", "rcur_del"):
        if not can_manage(team_id, cb.from_user.id):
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
        if action == "rcur_del" and len(parts) > 4 and parts[4].lstrip("-").isdigit():
            db.remove_role_curator(team_id, role.key, int(parts[4]))
            note = "Снял"
        text, markup = role_curators_view(team_id, role)
        await cb.message.edit_text(text, reply_markup=markup)
        await cb.answer(note)
        return

    if action == "roles":
        if not is_superadmin(cb.from_user.id):
            return
        await cb.message.edit_text(
            "<b>Роли команды</b>\nЖми на роль, чтобы поменять эмодзи/название/кол-во "
            "слотов, 🗑 — чтобы убрать.\n\n"
            "🕐/👥/✍️ переключает, как роль заполняется: 🕐 — обычная роль, кандидаты "
            "ищутся среди свободных в этот день; 👥 — среди уже занятых другим "
            "служением в этот день (например, «уборка» — нет смысла звать того, кто "
            "в этот день и не придёт); ✍️ — из ростера никого не подбираю, ты сам "
            "вписываешь текст (например, имя лидера группы прославления — оно "
            "меняется каждую неделю и не обязано быть человеком из команды).",
            reply_markup=kb.roles_menu(team_id),
        )
        await cb.answer()
        return

    if action == "role_mode":
        if not is_superadmin(cb.from_user.id):
            return
        mode = db.cycle_role_mode(team_id, arg)
        if mode is None:
            await cb.answer("Роли уже нет", show_alert=True)
            await cb.message.edit_text("<b>Роли команды</b>", reply_markup=kb.roles_menu(team_id))
            return
        await cb.message.edit_reply_markup(reply_markup=kb.roles_menu(team_id))
        await cb.answer({
            "serving": "Теперь среди уже занятых другим служением",
            "text": "Теперь текст от куратора — из ростера никого не подбираю",
            "normal": "Теперь среди свободных в этот день",
        }[mode])
        return

    if action == "role_add":
        if not is_superadmin(cb.from_user.id):
            return
        await state.set_state(RoleForm.waiting)
        await state.update_data(team_id=team_id, role_key=None)
        await cb.message.edit_text(ROLE_HELP, reply_markup=kb.role_form_cancel(team_id))
        await cb.answer()
        return

    if action == "role_edit":
        if not is_superadmin(cb.from_user.id):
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
            return
        role = db.role_by_key(team_id, arg)
        if not role:
            await cb.answer("Роли уже нет", show_alert=True)
            await cb.message.edit_text("<b>Роли команды</b>", reply_markup=kb.roles_menu(team_id))
            return
        if confirmed:
            db.delete_role(team_id, arg)
            await cb.message.edit_text("<b>Роли команды</b>", reply_markup=kb.roles_menu(team_id))
            await cb.answer("Удалил")
            return
        await cb.message.edit_text(
            f"Удалить роль «{esc(role.title)}»?\nПрошлые назначения не тронутся — просто "
            "не будет предлагаться дальше.",
            reply_markup=kb.role_delete_confirm(team_id, arg),
        )
        await cb.answer()
        return

    if action == "curator":
        if not is_superadmin(cb.from_user.id):
            return
        await state.set_state(CuratorForm.waiting)
        await state.update_data(team_id=team_id)
        await cb.message.edit_text(CURATOR_HELP, reply_markup=kb.curator_form_cancel(team_id))
        await cb.answer()
        return

    if action == "service_time":
        if not can_manage(team_id, cb.from_user.id):
            return
        if len(parts) > 3 and parts[3].isdigit() and 0 <= int(parts[3]) <= 6:
            weekday = int(parts[3])
            current = db.service_start_times(team_id).get(weekday)
            await state.set_state(ServiceTimeForm.waiting)
            await state.update_data(team_id=team_id, weekday=weekday)
            await cb.message.edit_text(
                f"<b>Начало служения · {kb.WEEKDAYS[weekday]}</b>\n"
                f"Сейчас: {current or 'не задано'}.\n\n"
                "Пришли время как ЧЧ:ММ, например 10:00. От него автопилот считает "
                "публикацию, а чек-листы — «за N минут». «выкл» — убрать этот день.",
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
            return
        if not (len(parts) > 3 and parts[3] == "yes"):
            broken = [
                c["title"] for c in db.checklists_for_team(team_id)
                if c["send_before"] is not None
            ]
            text = "Убрать время начала служения для всех дней?"
            if broken:
                text += (
                    "\n\n⚠️ Чек-листы «за N минут» перестанут отправляться: "
                    + ", ".join(esc(title) for title in broken[:5])
                    + ("…" if len(broken) > 5 else "")
                )
            await cb.message.edit_text(text, reply_markup=kb.service_time_clear_confirm(team_id))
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


@dp.message(RoleForm.waiting)
async def on_role_input(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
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
        slots = max(1, int(rest[-1]))
        rest = rest[:-1]
    title = " ".join(rest) or emoji
    if key:
        db.update_role(team_id, key, emoji=emoji, title=title, slots=slots, plural=title)
        note = f"Поменял: {emoji} {esc(title)} ({slots})"
    else:
        db.add_role(team_id, emoji, title, slots, title)
        note = f"Добавил: {emoji} {esc(title)} ({slots})"
    await state.clear()
    await state.update_data(team_id=team_id)
    await message.answer(note, reply_markup=kb.roles_menu(team_id))


@dp.message(TextRoleForm.waiting)
async def on_text_role_input(message: Message, state: FSMContext):
    data = await state.get_data()
    team_id, iso = data.get("team_id"), data.get("iso")
    role_key, slot = data.get("role_key"), data.get("slot")
    if team_id is None or not can_manage_role(team_id, role_key, message.from_user.id):
        await state.clear()
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("Пусто. Пришли текстом, кого поставить.")
        return
    s = db.get_schedule(team_id, iso)
    if not s:
        await state.clear()
        await state.update_data(team_id=team_id)
        await message.answer("Этого расписания уже нет.", reply_markup=kb.schedules_menu(team_id))
        return
    db.put_assignment(s["id"], role_key, slot, None, "confirmed", text)
    await state.clear()
    await state.update_data(team_id=team_id)
    text, markup = card_view(team_id, iso, message.from_user.id)
    await message.answer(text, reply_markup=markup)


async def resolve_tg_id(message: Message, team_id: int) -> Optional[int]:
    """tg id из пересланного сообщения, числа или @ника (ник — только если
    человек из этой команды уже жал «Старт»). None — не вышло, причину уже
    написали в ответ."""
    tg_id, username, _name = _from_forward(message)
    if tg_id is None and username is None:
        text = (message.text or "").strip()
        if text.startswith("@"):
            username = text[1:]
        elif text.lstrip("-").isdigit():
            tg_id = int(text)
        else:
            await message.answer("Не понял. Перешли сообщение или пришли @ник/id.")
            return None
    if tg_id is None and username:
        person = next(
            (p for p in db.all_people(team_id) if (p["username"] or "").lower() == username.lower()),
            None,
        )
        tg_id = person["tg_id"] if person else None
        if tg_id is None:
            await message.answer(
                f"Пока не знаю id @{username} — он должен хотя бы раз нажать «Старт» у "
                "бота. Попроси его сделать это и пришли ник ещё раз."
            )
    return tg_id


@dp.message(CuratorForm.waiting)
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


@dp.message(ServiceTimeForm.waiting)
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
    if weekday in db.service_days(team_id):
        today = date_cls.today()
        probe = (today + timedelta(days=(weekday - today.weekday()) % 7)).isoformat()
        start = db.service_start_for(team_id, probe)
        broken = [
            c["title"] for c in db.checklists_for_team(team_id)
            if c["send_before"] is not None and not checklist_rule_ok(c, start)
        ]
        if broken:
            note += (
                "\n\n⚠️ У чек-листов «за N минут» время не попадает в окно "
                "отправки: " + ", ".join(esc(title) for title in broken[:5])
                + ("…" if len(broken) > 5 else "") + ". Открой их и поправь правило."
            )
    await state.clear()
    await state.update_data(team_id=team_id)
    text, markup = service_time_view(team_id)
    await message.answer(f"{note}\n\n{text}", reply_markup=markup)


@dp.message(RoleCuratorForm.waiting)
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


# ---------- чек-листы ----------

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


def clock_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def minutes_clock(total: int) -> str:
    return f"{total // 60:02d}:{total % 60:02d}"


def team_service_start(team_id: int, iso: Optional[str] = None) -> Optional[str]:
    if not iso or iso == "-":
        return None
    return db.service_start_for(team_id, iso)


def checklist_rule(checklist, service_start: Optional[str]) -> tuple:
    """(когда отправлять, описание правила)."""
    window_start = NOTIFICATION_START_HOUR * 60
    window_end = NOTIFICATION_END_HOUR * 60
    if checklist["send_time"]:
        due = checklist["send_time"]
        if not (window_start <= clock_minutes(due) < window_end):
            return due, (
                f"в {due} (вне окна {NOTIFICATION_START_HOUR:02d}:00–"
                f"{NOTIFICATION_END_HOUR - 1:02d}:59, отправка не пройдёт)"
            )
        return due, f"в {due}"
    before = checklist["send_before"]
    if before is not None:
        if not service_start:
            return None, f"за {before} мин до служения (время начала не задано)"
        due = clock_minutes(service_start) - int(before)
        if due < 0:
            return None, f"за {before} мин до служения (время начала слишком раннее)"
        due_hhmm = minutes_clock(due)
        if not (window_start <= due < window_end):
            return due_hhmm, (
                f"за {before} мин до служения — в {due_hhmm} (вне окна "
                f"{NOTIFICATION_START_HOUR:02d}:00–{NOTIFICATION_END_HOUR - 1:02d}:59, "
                "отправка не пройдёт)"
            )
        return due_hhmm, f"за {before} мин до служения — в {due_hhmm}"
    return None, "не настроена"


def checklist_rule_any_day(checklist) -> tuple:
    """Правило без привязки к дате: показываем, в какие дни оно сработает."""
    if checklist["send_time"]:
        return checklist_rule(checklist, None)
    before = checklist["send_before"]
    if before is None:
        return None, "не настроена"
    times = db.service_start_times(checklist["team_id"])
    if not times:
        return None, f"за {before} мин до служения (время начала не задано)"
    window_start = NOTIFICATION_START_HOUR * 60
    window_end = NOTIFICATION_END_HOUR * 60
    valid, invalid = [], []
    for weekday, start in sorted(times.items()):
        due = clock_minutes(start) - int(before)
        if due >= 0 and window_start <= due < window_end:
            valid.append((weekday, due))
        else:
            invalid.append(weekday)
    if valid:
        label = f"за {before} мин: " + ", ".join(
            f"{kb.WEEKDAYS[weekday]} в {minutes_clock(due)}" for weekday, due in valid
        )
    else:
        label = f"за {before} мин (ни один день не попадает в окно отправки)"
    if invalid:
        label += " · вне окна: " + ", ".join(kb.WEEKDAYS[weekday] for weekday in invalid)
    return None, label


def checklist_rule_ok(checklist, service_start: Optional[str]) -> bool:
    due, _ = checklist_rule(checklist, service_start)
    if not due:
        return False
    minutes = clock_minutes(due)
    return NOTIFICATION_START_HOUR * 60 <= minutes < NOTIFICATION_END_HOUR * 60


def checklist_dates(checklist) -> list:
    """Даты вокруг сегодня: до пяти прошлых и до пяти будущих. Прошлые нужны,
    чтобы открыть историю отметок; будущие — чтобы отметить заранее."""
    today = date_cls.today()
    rows = db.checklist_schedule_dates(
        checklist["id"], checklist["role"],
        (today - timedelta(days=30)).isoformat(),
        (today + timedelta(days=60)).isoformat(),
    )
    if not rows:
        rows = db.schedules_from(checklist["team_id"], today.isoformat())
    iso = today.isoformat()
    past = [r for r in rows if r["date"] < iso][-5:]
    future = [r for r in rows if r["date"] >= iso][:5]
    return past + future


def pick_checklist_date(dates: list) -> Optional[str]:
    """Ближайшая дата для открытия по умолчанию: сегодня или ближайшее будущее."""
    today = date_cls.today().isoformat()
    for d in dates:
        if d["date"] >= today:
            return d["date"]
    return dates[-1]["date"] if dates else None


def parse_checklist_items(text: str) -> list[str]:
    """Пункты из одного сообщения: каждая непустая строка — отдельный пункт."""
    return [line.strip() for line in text.splitlines() if line.strip()][:50]


def next_checklist_status(status: Optional[str]) -> Optional[str]:
    """Цикл отметки: ⬜ → ✅ → ⚠️ → ➖ → ⬜."""
    return {"ok": "issue", "issue": "na", "na": None}.get(status, "ok")


def checklist_text(
    checklist, iso: Optional[str], items: list, can_mark: bool, can_edit: bool,
    is_past: bool = False, show_rule: bool = True,
) -> str:
    role = db.role_by_key(checklist["team_id"], checklist["role"]) if checklist["role"] else None
    scope = f"{role.emoji} {esc(role.title)}" if role else "👥 Вся команда"
    when = scheduler.human_date(iso) if iso else "расписание ещё не создано"
    if iso:
        start = team_service_start(checklist["team_id"], iso)
        if start or checklist["send_before"] is None:
            due, rule = checklist_rule(checklist, start)
        else:
            due, rule = checklist_rule_any_day(checklist)
    else:
        due, rule = checklist_rule_any_day(checklist)
    done = sum(1 for i in items if i["status"] == "ok")
    na = sum(1 for i in items if i["status"] == "na")
    issues = [i for i in items if i["status"] == "issue"]
    progress = f"Проверено: {done}/{len(items)}"
    if na:
        progress += f" · ➖ неприменимо: {na}"
    if issues:
        progress += f" · ⚠️ проблем: {len(issues)}"
    lines = [
        f"<b>✅ {esc(checklist['title'])}</b>",
        f"{scope} · {when}",
        progress,
    ]
    if show_rule:
        lines.append(
            f"⏰ Отправка ответственным: {esc(rule)}" if due
            else (f"⏳ Отправка: {esc(rule)}"
                  if checklist["send_before"] is not None
                  else "⏰ Автоотправка не настроена")
        )
        days = db.checklist_weekdays(checklist)
        if len(days) < 7:
            lines.append(
                "📅 Дни: " + ", ".join(kb.WEEKDAYS[d] for d in sorted(days)) + "."
            )
    if not items:
        lines.append("\nПунктов пока нет.")
        if can_edit:
            lines.append("Добавь их в карточке чек-листа.")
    elif can_mark:
        lines.append("\nНажми пункт: ⬜ → ✅ → ⚠️ → ➖.")
    elif is_past:
        lines.append("\n📜 Прошлая дата — только просмотр.")
    else:
        lines.append("\nОтмечать может тот, кто служит на этой роли в этот день, и куратор.")
    marked = [i for i in items if i["status"]]
    if marked:
        by_name = {}
        for item in marked:
            name = item["marker"] or "без имени"
            by_name[name] = by_name.get(name, 0) + 1
        names = ", ".join(
            f"{esc(name)} — {n}"
            for name, n in sorted(by_name.items(), key=lambda pair: (-pair[1], pair[0]))
        )
        last = max((i["updated_at"] for i in marked if i["updated_at"]), default="")
        line = f"\n👤 Отметили: {names}"
        if last:
            line += f" · последняя {last[11:16]}"
        lines.append(line)
    if issues:
        lines.append("\nТребует внимания:")
        for item in issues[:12]:
            text = item["text"] if len(item["text"]) <= 100 else item["text"][:99] + "…"
            marker = f" — {esc(item['marker'])}" if item["marker"] else ""
            lines.append(f"• {esc(text)}{marker}")
        if len(issues) > 12:
            lines.append(f"… и ещё {len(issues) - 12}")
    return "\n".join(lines)


CHECKLIST_PAGE_SIZE = 25
CHECKLIST_ITEM_PAGE_SIZE = 15


def checklist_day_stats(checklist, iso: Optional[str]):
    """Пункты и прогресс на дату; None, если расписания нет."""
    if not iso:
        return None
    schedule = db.get_schedule(checklist["team_id"], iso)
    if not schedule:
        return None
    is_past = iso < date_cls.today().isoformat()
    items = db.checklist_state(
        checklist["id"], schedule["id"], include_archived=is_past
    )
    done = sum(1 for i in items if i["status"] in ("ok", "na"))
    issues = sum(1 for i in items if i["status"] == "issue")
    return {
        "schedule": schedule,
        "items": items,
        "total": len(items),
        "done": done,
        "issues": issues,
    }


def checklist_short_date(iso: str) -> str:
    d = date_cls.fromisoformat(iso)
    return f"{d.day:02d}.{d.month:02d}"


def checklist_menu_entries(team_id: int, rows: list) -> list:
    """Строки меню: название, статус ближайшей даты и сама дата для ▶️."""
    entries = []
    for checklist in rows:
        role = (
            db.role_by_key(team_id, checklist["role"])
            if checklist["role"] else None
        )
        prefix = f"{role.emoji} {role.title}: " if role else "👥 Вся команда: "
        title = f"{prefix}{checklist['title']}"
        if len(title) > 48:
            title = title[:47] + "…"
        dates = checklist_dates(checklist)
        iso = pick_checklist_date(dates) if dates else None
        stats = checklist_day_stats(checklist, iso) if iso else None
        if stats:
            total, done, issues = (
                stats["total"], stats["done"], stats["issues"]
            )
            if not total:
                status = "пусто"
            elif issues:
                status = f"⚠️ {issues}"
            elif done >= total:
                status = "✅"
            elif done:
                status = f"⏳ {done}/{total}"
            else:
                status = f"⬜ 0/{total}"
            label = f"{title} · {status}"
        else:
            label = f"{title} · нет дат"
        entries.append({"id": checklist["id"], "label": label, "iso": iso})
    return entries


def checklist_view(
    team_id: int, checklist, iso: Optional[str], user_id: int,
    aid: int = 0, page: int = 0,
) -> tuple:
    """Экран прохождения: только отметки, без редактирования."""
    can_edit = can_edit_checklist(team_id, checklist["role"], user_id)
    chosen = None
    if iso and iso != "-" and db.get_schedule(team_id, iso):
        chosen = iso
    else:
        dates = checklist_dates(checklist)
        if not can_edit:
            dates = [
                d for d in dates
                if assigned_on_checklist(
                    team_id, checklist["role"], d["date"], user_id
                )
            ]
        chosen = pick_checklist_date(dates) if dates else None
    schedule = db.get_schedule(team_id, chosen) if chosen else None
    schedule_id = schedule["id"] if schedule else None
    is_past = bool(chosen and chosen < date_cls.today().isoformat())
    all_items = db.checklist_state(
        checklist["id"], schedule_id, include_archived=is_past
    )
    can_mark = can_mark_on_date(
        team_id, checklist["role"], schedule_id, user_id, chosen
    )
    text = checklist_text(
        checklist, chosen, all_items, can_mark, can_edit, is_past,
        show_rule=False,
    )
    pages = max(
        1, (len(all_items) + CHECKLIST_PAGE_SIZE - 1) // CHECKLIST_PAGE_SIZE
    )
    page = min(max(page, 0), pages - 1)
    items = all_items[
        page * CHECKLIST_PAGE_SIZE:(page + 1) * CHECKLIST_PAGE_SIZE
    ]
    markup = kb.checklist_screen(
        team_id, checklist, chosen, items, can_mark, can_edit, aid, page, pages
    )
    return text, markup, chosen


def checklist_card_view(team_id: int, checklist):
    """Карточка управления: отдельно прохождение, пункты, правило и история."""
    dates = checklist_dates(checklist)
    iso = pick_checklist_date(dates) if dates else None
    role = (
        db.role_by_key(team_id, checklist["role"])
        if checklist["role"] else None
    )
    scope = f"{role.emoji} {esc(role.title)}" if role else "👥 Вся команда"
    _, rule = checklist_rule_any_day(checklist)
    has_rule = bool(
        checklist["send_time"] or checklist["send_before"] is not None
    )
    days = db.checklist_weekdays(checklist)
    lines = [
        f"<b>✅ {esc(checklist['title'])}</b>",
        scope,
        f"⏰ Отправка: {esc(rule)}" if has_rule else "⏰ Отправка не настроена.",
    ]
    if len(days) < 7:
        lines.append(
            "📅 Дни: " + ", ".join(kb.WEEKDAYS[d] for d in sorted(days)) + "."
        )
    item_count = len(db.checklist_state(checklist["id"], None))
    lines.append(f"Пунктов: {item_count}.")
    stats = checklist_day_stats(checklist, iso)
    if stats:
        status = f"Проверено: {stats['done']}/{stats['total']}"
        if stats["issues"]:
            status += f" · ⚠️ {stats['issues']}"
        elif stats["total"] and stats["done"] >= stats["total"]:
            status += " · закрыт"
        lines.append(f"{scheduler.human_date(iso)}: {status}")
    else:
        lines.append(
            "Расписаний пока нет — пройти можно будет после его создания."
        )
    if not item_count:
        lines.append("\nПунктов пока нет — открой «✏️ Пункты» и добавь.")
    return "\n".join(lines), kb.checklist_card_screen(team_id, checklist, iso)


def checklist_items_view(
    team_id: int, checklist, iso: Optional[str], page: int = 0
):
    all_items = db.checklist_state(checklist["id"], None)
    pages = max(
        1,
        (len(all_items) + CHECKLIST_ITEM_PAGE_SIZE - 1)
        // CHECKLIST_ITEM_PAGE_SIZE,
    )
    page = min(max(page, 0), pages - 1)
    items = all_items[
        page * CHECKLIST_ITEM_PAGE_SIZE:(page + 1) * CHECKLIST_ITEM_PAGE_SIZE
    ]
    lines = [f"<b>✏️ Пункты «{esc(checklist['title'])}»</b>"]
    if all_items:
        lines.append(
            "\nНажми на пункт, чтобы изменить текст. "
            "Стрелки меняют порядок, 🗑 удаляет."
        )
    else:
        lines.append("\nПунктов пока нет.")
    markup = kb.checklist_items_screen(
        team_id, checklist, iso, items, page, pages
    )
    return "\n".join(lines), markup


def checklist_rule_view(team_id: int, checklist, iso: Optional[str]):
    days = db.checklist_weekdays(checklist)
    _, rule = checklist_rule_any_day(checklist)
    has_rule = bool(
        checklist["send_time"] or checklist["send_before"] is not None
    )
    times = db.service_start_times(team_id)
    lines = [
        f"<b>⏰ Отправка «{esc(checklist['title'])}»</b>",
        f"\nСейчас: {esc(rule) if has_rule else 'не настроена'}.",
        "Дни: " + (
            "каждый день" if len(days) == 7
            else ", ".join(kb.WEEKDAYS[d] for d in sorted(days))
        ) + ".",
    ]
    if times:
        lines.append(
            "Начало служения: " + ", ".join(
                f"{kb.WEEKDAYS[wd]} {value}"
                for wd, value in sorted(times.items())
            ) + "."
        )
    else:
        lines.append("Начало служения не задано — «за N минут» не сработает.")
    lines.append("\nНажми день, чтобы включить или выключить.")
    markup = kb.checklist_rule_screen(
        team_id, checklist, iso, days, has_rule
    )
    return "\n".join(lines), markup


def checklist_history_view(team_id: int, checklist):
    dates = checklist_dates(checklist)
    lines = [f"<b>📅 История «{esc(checklist['title'])}»</b>"]
    entries = []
    for d in dates:
        iso = d["date"]
        stats = checklist_day_stats(checklist, iso)
        if not stats:
            continue
        total, done, issues = stats["total"], stats["done"], stats["issues"]
        if total and done >= total:
            icon = "✅"
        elif issues:
            icon = "⚠️"
        elif done:
            icon = "⏳"
        else:
            icon = "⬜"
        detail = f"{done}/{total}"
        if issues:
            detail += f" · ⚠️ {issues}"
        lines.append(f"• {scheduler.human_date(iso)} — {icon} {detail}")
        entries.append((iso, f"{checklist_short_date(iso)} · {detail}"))
    if not entries:
        lines.append("\nРасписаний пока нет.")
    else:
        lines.append("\nНажми дату, чтобы открыть.")
    markup = kb.checklist_history_screen(team_id, checklist, entries)
    return "\n".join(lines), markup


def visible_checklists(team_id: int, user_id: int) -> list:
    """Чек-листы, доступные пользователю: куратору команды — все, куратору
    роли — только по его ролям (общекомандные ему не показываем)."""
    scope = role_scope(team_id, user_id)
    rows = db.checklists_for_team(team_id)
    if scope is None:
        return rows
    return [c for c in rows if c["role"] and c["role"] in scope]


async def show_checklists_menu(cb: CallbackQuery, team_id: int, user_id: int, note: str = ""):
    rows = visible_checklists(team_id, user_id)
    entries = checklist_menu_entries(team_id, rows)
    text = "<b>✅ Чек-листы</b>\n\n" + (
        "Название открывает карточку, ▶️ — сразу прохождение." if rows
        else "Пока пусто. Создай первый чек-лист — для команды или отдельной роли."
    )
    if note:
        text += f"\n\n{note}"
    await cb.message.edit_text(
        text, reply_markup=kb.checklists_menu(
            team_id, entries,
            can_create=bool(role_scope(team_id, user_id))
            or can_manage(team_id, user_id),
        )
    )


def assigned_on_checklist(team_id: int, role: Optional[str], iso: Optional[str], user_id: int) -> bool:
    """Стоит ли пользователь на этой роли в этот день (для доступа без консоли)."""
    if not iso or iso == "-":
        return False
    schedule = db.get_schedule(team_id, iso)
    if not schedule:
        return False
    return any(
        a["tg_id"] == user_id
        and a["status"] in ("pending", "confirmed")
        and (role is None or a["role"] == role)
        for a in db.assignments_of(schedule["id"])
    )


@dp.callback_query(F.data.startswith("cl:"))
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


@dp.callback_query(F.data.startswith("clr:"))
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


@dp.message(ChecklistForm.waiting_title)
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


@dp.message(ChecklistForm.waiting_item)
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


@dp.message(ChecklistForm.waiting_item_edit)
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


@dp.message(ChecklistForm.waiting_time)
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


@dp.message(ChecklistForm.waiting_before)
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


# ---------- переименование человека ----------

class RenamePerson(StatesGroup):
    waiting = State()


@dp.callback_query(F.data.startswith("rn:"))
async def cb_rename_start(cb: CallbackQuery, state: FSMContext):
    pid = int(cb.data.split(":")[1])
    p = db.get_person(pid)
    if not p or not can_manage(p["team_id"], cb.from_user.id):
        return
    await state.set_state(RenamePerson.waiting)
    await state.update_data(person_id=pid)
    await cb.message.edit_text(
        f"Как теперь зовут {esc(p['name'])}? Пришли новое имя текстом.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.btn("Отмена", f"pp:{pid}")]]),
    )
    await cb.answer()


@dp.message(RenamePerson.waiting)
async def on_rename_input(message: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("person_id")
    p = db.get_person(pid) if pid else None
    if not p or not can_manage(p["team_id"], message.from_user.id):
        await state.clear()
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("Пусто. Пришли имя текстом.")
        return
    db.rename(pid, name)
    await state.clear()
    await state.update_data(team_id=p["team_id"])
    await message.answer(
        f"Теперь это <b>{esc(name)}</b>.", reply_markup=kb.person(pid, p["team_id"])
    )


# ---------- посты с трансляциями: Telegram и MAX ----------

MAXPOST_INTRO = (
    "<b>Пост с трансляциями</b>\n\n"
    "Пришли картинку (можно с подписью) и до трёх ссылок — YouTube, RuTube "
    "и VK Видео. Порядок любой, ссылки узнаю сам.\n\n"
    "Опубликую в Telegram-канал и MAX-канал. Подпись к картинке станет текстом "
    "поста. Когда всё готово — жми «Опубликовать»."
)


class MaxPost(StatesGroup):
    collecting = State()


class EditorForm(StatesGroup):
    waiting = State()


EDITOR_HELP = (
    "<b>Редактор каналов</b>\n\n"
    "Перешли мне сообщение человека — возьму его telegram id. Или пришли id числом.\n\n"
    "Редактор сможет публиковать посты с трансляциями в Telegram и MAX, "
    "но не настраивать каналы."
)


# Два быстрых нажатия «Опубликовать» не должны дать два поста в канале.
max_publishing = set()


@dp.channel_post()
async def on_channel_post(message: Message):
    """Пост, опубликованный прямо в Telegram-канале, уходит в MAX."""
    try:
        await mirror.on_tg_post(bot, message)
    except Exception:
        log.exception("не удалось переслать пост Telegram в MAX")


def empty_draft() -> dict:
    return {
        "links": {}, "text": "", "photo": "", "file": "", "file_name": "",
        "file_type": "", "sent_max": False, "sent_tg": False,
    }


def max_channel() -> str:
    return mirror.max_channel()


def tg_post_channel() -> str:
    return mirror.tg_channel()


def tg_post_title() -> str:
    return db.get_app_setting("tg_post_chat_title") or tg_post_channel() or "Telegram-канал"


def max_ready() -> bool:
    return bool(MAX_BOT_TOKEN and max_channel())


def tg_ready() -> bool:
    return bool(tg_post_channel())


def max_apply(draft: dict, text: str):
    links, rest, unknown = max_post.split_message(text or "")
    draft["links"].update(links)
    if rest:
        draft["text"] = rest  # последняя подпись/текст важнее прежнего
    return links, rest, unknown


def max_unknown_note(unknown: list) -> str:
    if not unknown:
        return ""
    shown = ", ".join(esc(url) for url in unknown[:3])
    if len(shown) > 300:
        shown = shown[:300] + "…"
    more = f" и ещё {len(unknown) - 3}" if len(unknown) > 3 else ""
    return f"Не понял: {shown}{more}\nНужны ссылки YouTube, RuTube или VK Видео."


def channel_state(draft: dict, key: str, ready: bool) -> str:
    if draft.get(key):
        return "✅ опубликовано"
    return "—" if ready else "не настроен"


def max_status(draft: dict) -> str:
    lines = ["<b>Черновик поста</b>", ""]
    lines.append("Картинка: " + ("✅" if draft.get("photo") or draft.get("file") else "—"))
    text = draft.get("text") or ""
    lines.append("Текст: " + (esc(text[:300]) + ("…" if len(text) > 300 else "") if text else "—"))
    lines.append("Ссылки:")
    links = draft.get("links") or {}
    for key, title in max_post.PROVIDERS:
        lines.append(("✅ " if key in links else "— ") + esc(title))
    lines.append("")
    lines.append("Telegram: " + channel_state(draft, "sent_tg", tg_ready()))
    lines.append("MAX: " + channel_state(draft, "sent_max", max_ready()))
    if not links:
        lines.append("\nПришли хотя бы одну ссылку.")
    return "\n".join(lines)


async def max_preview(message: Message, draft: dict, note: str = ""):
    text = max_status(draft)
    if note:
        text += "\n\n" + note
    markup = kb.maxpost_draft(bool(draft.get("links")))
    if draft.get("photo"):
        await message.answer_photo(draft["photo"], caption=text[:1024], reply_markup=markup)
    else:
        await message.answer(text[:4000], reply_markup=markup)


def telegram_markup(links: dict):
    rows = [
        [InlineKeyboardButton(text=text, url=url) for text, url in row]
        for row in max_post.link_rows(links)
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def publish_telegram(chat_id, draft: dict):
    """Тот же пост в Telegram-канал: картинка и кнопки-ссылки."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        pass
    links = draft["links"]
    markup = telegram_markup(links)
    text = draft.get("text") or ""
    try:
        if draft.get("photo"):
            return await bot.send_photo(
                chat_id, draft["photo"], caption=text[:1024] or None,
                reply_markup=markup, parse_mode=None)
        if draft.get("file"):
            return await bot.send_document(
                chat_id, draft["file"], caption=text[:1024] or None,
                reply_markup=markup, parse_mode=None)
        return await bot.send_message(
            chat_id, text[:4096] or "Трансляция",
            reply_markup=markup, parse_mode=None)
    except TelegramBadRequest:
        # картинку/файл не приняли — публикуем текстом со ссылками
        tail = "\n".join(
            f"{title}: {url}" for row in max_post.link_rows(links) for title, url in row
        )
        full = f"{text[:3000]}\n\n{tail}".strip() or "Трансляция"
        return await bot.send_message(
            chat_id, full[:4096], reply_markup=markup, parse_mode=None)


def editors_text() -> str:
    rows = db.all_editors()
    if not rows:
        return (
            "<b>Редакторы</b>\n\nПока никого.\n"
            "Редактор сможет публиковать посты с трансляциями в Telegram и MAX, "
            "но не настраивать каналы."
        )
    lines = [
        "<b>Редакторы</b>", "",
        "Могут публиковать посты, но не настраивать каналы.", "",
    ]
    for e in rows:
        nick = f" @{e['username']}" if e["username"] else ""
        lines.append(f"• {esc(e['name'] or 'id')}{esc(nick)} (<code>{e['tg_id']}</code>)")
    return "\n".join(lines)


@dp.message(Command("maxpost"))
async def cmd_maxpost(message: Message, state: FSMContext):
    if message.chat.type != "private" or not can_publish(message.from_user.id):
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())


@dp.callback_query(F.data == "maxpost")
async def cb_maxpost(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer()


@dp.message(MaxPost.collecting, F.photo)
async def on_maxpost_photo(message: Message, state: FSMContext):
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    draft["photo"] = message.photo[-1].file_id
    draft["file"] = ""
    _, _, unknown = max_apply(draft, message.caption or "")
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@dp.message(MaxPost.collecting, F.document)
async def on_maxpost_file(message: Message, state: FSMContext):
    doc = message.document
    if not (doc.mime_type or "").startswith("image/"):
        await message.answer("Это не картинка. Пришли изображение или фото.")
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    draft.update(
        photo="", file=doc.file_id,
        file_name=doc.file_name or "image.jpg",
        file_type=doc.mime_type,
    )
    _, _, unknown = max_apply(draft, message.caption or "")
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@dp.callback_query(F.data == "mx:reset")
async def cb_maxpost_reset(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.set_state(MaxPost.collecting)
    await state.update_data(maxpost=empty_draft())
    await cb.message.answer(MAXPOST_INTRO, reply_markup=kb.maxpost_cancel())
    await cb.answer("Очистил")


@dp.callback_query(F.data == "mx:cancel")
async def cb_maxpost_cancel(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await show_teams_screen(cb.message, cb.from_user.id)
    await cb.answer()


@dp.callback_query(F.data == "mx:go")
async def cb_maxpost_publish(cb: CallbackQuery, state: FSMContext):
    if not can_publish(cb.from_user.id):
        await cb.answer()
        return
    uid = cb.from_user.id
    if uid in max_publishing:
        await cb.answer("Уже публикую…")
        return
    max_publishing.add(uid)
    try:
        draft = (await state.get_data()).get("maxpost") or {}
        if not draft.get("links"):
            await cb.answer("Сначала пришли ссылку", show_alert=True)
            return
        if not max_ready() and not tg_ready():
            await cb.answer("Каналы не настроены", show_alert=True)
            if is_superadmin(cb.from_user.id):
                await cb.message.answer(
                    "Не опубликовать: ни Telegram-канал, ни MAX-канал не настроены.\n"
                    "Telegram: добавь бота админом в канал — id сохраню сам.\n"
                    "MAX: /maxchannel."
                )
            else:
                await cb.message.answer(
                    "Каналы ещё не настроены — попроси суперадмина настроить "
                    "Telegram-канал и MAX."
                )
            return
        await cb.answer("Публикую…")
        results = []

        if max_ready() and not draft.get("sent_max"):
            image = None
            filename, content_type = "image.jpg", "image/jpeg"
            try:
                if draft.get("photo"):
                    buf = await bot.download(draft["photo"])
                    image = buf.read() if buf else None
                elif draft.get("file"):
                    buf = await bot.download(draft["file"])
                    image = buf.read() if buf else None
                    filename = draft.get("file_name") or "image.jpg"
                    content_type = draft.get("file_type") or "image/jpeg"
                payload, mode = await max_post.publish(
                    MAX_BOT_TOKEN, MAX_API_URL, max_channel(), draft.get("text") or "",
                    draft["links"], image, filename, content_type, MAX_CA_FILE,
                )
                # Это ручная публикация, а не зеркало: обратно её не пересылаем.
                mirror.ignore("max", max_post.message_id(payload))
                draft["sent_max"] = True
                results.append(f"MAX ✅ ({mode})")
            except Exception as e:
                log.exception("MAX: пост не опубликован")
                results.append(f"MAX ❌ {e}")
        elif draft.get("sent_max"):
            results.append("MAX ✅ уже")
        else:
            results.append("MAX — не настроен")

        if tg_ready() and not draft.get("sent_tg"):
            try:
                sent = await publish_telegram(tg_post_channel(), draft)
                mirror.ignore("tg", getattr(sent, "message_id", ""))
                draft["sent_tg"] = True
                results.append("Telegram ✅")
            except Exception as e:
                log.exception("Telegram: пост не опубликован")
                results.append(f"Telegram ❌ {e}")
        elif draft.get("sent_tg"):
            results.append("Telegram ✅ уже")
        else:
            results.append("Telegram — не настроен")

        await state.update_data(maxpost=draft)
        if draft.get("sent_max") and draft.get("sent_tg"):
            await state.clear()
            await cb.message.answer("Опубликовано:\n" + "\n".join(results))
            await show_teams_screen(cb.message, cb.from_user.id)
        else:
            await cb.message.answer(
                "Опубликовано не везде:\n" + "\n".join(results)
                + "\n\nИсправь и нажми «Опубликовать» ещё раз — уже отправленное "
                "повторно не уйдёт."
            )
    finally:
        max_publishing.discard(uid)


@dp.message(Command("postchannel"))
async def cmd_postchannel(message: Message, command: CommandObject = None):
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip() if command else ""
    if arg.lstrip("-").isdigit():
        # У канала в Telegram id начинается с -100; голое число — его хвост.
        chat_id = arg if arg.startswith("-") else f"-100{arg}"
        db.set_app_setting("tg_post_chat_id", chat_id)
        db.set_app_setting("tg_post_chat_title", chat_id)
        await message.answer(f"Запомнил Telegram-канал <code>{esc(chat_id)}</code>.")
        return
    current = tg_post_channel()
    if current:
        await message.answer(
            f"Посты идут в Telegram-канал «{esc(tg_post_title())}» "
            f"(<code>{esc(current)}</code>).\n"
            "Чтобы сменить: добавь бота админом в новый канал — id сохраню сам, "
            "или пришли <code>/postchannel -100…</code>."
        )
    else:
        await message.answer(
            "Добавь меня администратором в Telegram-канал — id сохраню сам. "
            "Либо пришли <code>/postchannel -100…</code>."
        )


@dp.callback_query(F.data == "editors")
async def cb_editors(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await cb.message.edit_text(editors_text(), reply_markup=kb.editors_menu(db.all_editors()))
    await cb.answer()


@dp.callback_query(F.data == "ed:add")
async def cb_editor_add(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await state.set_state(EditorForm.waiting)
    await cb.message.edit_text(EDITOR_HELP, reply_markup=kb.cancel_to("editors"))
    await cb.answer()


@dp.callback_query(F.data.startswith("ed:del:"))
async def cb_editor_del(cb: CallbackQuery, state: FSMContext):
    if not is_superadmin(cb.from_user.id):
        await cb.answer()
        return
    try:
        tg_id = int(cb.data.rsplit(":", 1)[1])
    except ValueError:
        await cb.answer()
        return
    db.remove_editor(tg_id)
    await cb.message.edit_text(editors_text(), reply_markup=kb.editors_menu(db.all_editors()))
    await cb.answer("Снял доступ")


@dp.message(Command("maxchannel"))
async def cmd_maxchannel(message: Message, command: CommandObject = None):
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip() if command else ""
    if arg.lstrip("-").isdigit():
        db.set_app_setting("max_channel_id", arg)
        await message.answer(f"Запомнил канал MAX: <code>{esc(arg)}</code>.")
        return
    if not MAX_BOT_TOKEN:
        await message.answer("Не задан MAX_BOT_TOKEN в .env.")
        return
    if mirror.webhook_mode():
        await message.answer(
            "В режиме вебхука авто-поиск канала недоступен: long polling занят. "
            "Пришли chat_id вручную: <code>/maxchannel -100…</code>."
        )
        return
    await message.answer(
        "Жду событие от MAX. Удали MAX-бота из канала и добавь снова — "
        "у меня есть 60 секунд, чтобы поймать chat_id."
    )
    try:
        chat_id = await max_post.find_channel(MAX_BOT_TOKEN, MAX_API_URL, 60, MAX_CA_FILE)
    except Exception as e:
        await message.answer(
            f"MAX не ответил: {esc(e)}\n"
            "Можно прислать chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    if not chat_id:
        await message.answer(
            "Не поймал событие. Проверь, что MAX-бот добавлен в канал, и повтори "
            "или пришли chat_id вручную: <code>/maxchannel -100…</code>"
        )
        return
    db.set_app_setting("max_channel_id", chat_id)
    await message.answer(f"Готово: публикую в канал <code>{esc(chat_id)}</code>.")


@dp.message(Command("mirror"))
async def cmd_mirror(message: Message, command: CommandObject = None):
    """Автоматическое зеркало Telegram-канал <-> MAX-канал."""
    if message.chat.type != "private" or not is_superadmin(message.from_user.id):
        return
    arg = (command.args or "").strip().lower() if command else ""
    if arg in ("on", "вкл", "1"):
        db.set_app_setting("mirror_enabled", "1")
        # Следующий опрос MAX начнётся с текущего места, без старой очереди.
        db.set_app_setting("max_update_marker", "")
        db.set_app_setting("max_mirror_since", "")
        await message.answer(
            "Зеркало включено: новый пост в одном канале уйдёт в другой."
        )
        return
    if arg in ("off", "выкл", "0"):
        db.set_app_setting("mirror_enabled", "0")
        db.set_app_setting("max_update_marker", "")
        await message.answer("Зеркало выключено.")
        return
    await message.answer(
        mirror.status_text()
        + "\n\nПост, опубликованный в одном канале, автоматически уходит в другой.\n"
        "<code>/mirror on</code> или <code>/mirror off</code> — переключить."
    )


# ---------- служебные команды ----------

@dp.message(Command("help"))
async def cmd_help(message: Message):
    uid = message.from_user.id
    if not has_console_access(uid):
        await message.answer("Я напишу тебе, когда нужно будет послужить 🙂")
        return
    if db.is_editor(uid) and not is_superadmin(uid) and not accessible_teams(uid):
        await message.answer(
            "Ты редактор каналов. Открой /menu → «📢 Пост в каналы» и пришли "
            "картинку и ссылки на трансляции — опубликую их в Telegram и MAX."
        )
        return
    await message.answer(HOWTO, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]))


# Регистрируется после команд: иначе перехватил бы /help и /maxchannel.
@dp.message(EditorForm.waiting)
async def on_editor_input(message: Message, state: FSMContext):
    if not is_superadmin(message.from_user.id):
        await state.clear()
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        await state.clear()
        await show_teams_screen(message, message.from_user.id)
        return
    tg_id, username, name = _from_forward(message)
    if tg_id is None and username is None and text:
        if text.lstrip("-").isdigit():
            tg_id = int(text)
        elif text.startswith("@"):
            username = text[1:]
    if tg_id is None and username:
        person = db.find_person_by_username(username)
        if person and person["tg_id"]:
            tg_id = person["tg_id"]
            name = name or person["name"]
    if tg_id is None:
        await message.answer(
            "Не понял. Перешли сообщение человека или пришли его tg id числом."
        )
        return
    if not name or not username:
        try:
            chat = await bot.get_chat(tg_id)
            name = name or chat.first_name or chat.title
            username = username or chat.username
        except Exception:
            pass
    db.add_editor(tg_id, name, username)
    await state.clear()
    note = ""
    try:
        await bot.send_message(
            tg_id,
            "Тебя назначили редактором каналов. Открой /menu → «📢 Пост в каналы»: "
            "пришли картинку и ссылки на трансляции, я опубликую их в Telegram и MAX.",
        )
    except Exception as e:
        note = "\n⚠️ Написать ему не смог — пусть нажмёт «Старт» у бота."
        log.warning("не отправил уведомление редактору %s: %s", tg_id, e)
    await message.answer(
        f"Добавил редактора: <b>{esc(name or tg_id)}</b>{note}\n\n{editors_text()}",
        reply_markup=kb.editors_menu(db.all_editors()),
    )


# Регистрируется после команд — иначе он перехватил бы /maxchannel и /help
# во время сбора черновика.
@dp.message(MaxPost.collecting)
async def on_maxpost_text(message: Message, state: FSMContext):
    text = message.text or ""
    if text.startswith("/"):
        # неизвестная команда: выходим из редактора, не записывая её в текст поста
        await state.clear()
        await show_teams_screen(message, message.from_user.id)
        return
    draft = (await state.get_data()).get("maxpost") or empty_draft()
    links, rest, unknown = max_apply(draft, text)
    if not links and not rest and not unknown:
        await message.answer("Пришли картинку, текст или ссылку на трансляцию.")
        return
    await state.update_data(maxpost=draft)
    await max_preview(message, draft, max_unknown_note(unknown))


@dp.errors()
async def on_error(event: ErrorEvent):
    """Гасим то, что чинить нечего: старые нажатия и повторную отрисовку меню."""
    exc = event.exception
    text = str(exc)
    if isinstance(exc, TelegramBadRequest):
        if "query is too old" in text or "query ID is invalid" in text:
            log.info("нажатие устарело — бот в тот момент не работал")
            return True
        if "message is not modified" in text:
            return True
    if isinstance(exc, TelegramNetworkError):
        # известная особенность этого хоста (см. deploy/README.md): сеть до
        # Telegram периодически моргает на несколько минут, telegram-ip.timer
        # сам её чинит. Если это случилось прямо во время ответа на нажатие —
        # клиент увидит просто «Произошла ошибка», без объяснений. Пробуем
        # хотя бы ответить на callback тем же запросом чуть погодя.
        cb = getattr(event.update, "callback_query", None)
        if cb is not None:
            try:
                await cb.answer(
                    "Сеть до Telegram моргнула — попробуй ещё раз через минуту-две",
                    show_alert=True,
                )
            except Exception:
                pass
        log.warning("сеть до Telegram моргнула при обработке апдейта: %s", exc)
        return True
    log.exception("ошибка при обработке апдейта: %s", exc)
    return True


@dp.message(F.chat.type == "private")
async def fallback(message: Message):
    pending = PENDING_TOPIC_NAME.pop(message.from_user.id, None)
    if pending:
        team_id, chat_id, chat_title, thread_id = pending
        team = db.get_team(team_id)
        if not team:
            return
        label = (message.text or "").strip() or f"Тема {thread_id or 'общая'}"
        db.set_setting(team_id, "publish_chat", chat_id)
        db.set_setting(team_id, "publish_chat_title", chat_title or str(chat_id))
        db.set_setting(team_id, "publish_thread_id", thread_id or "")
        db.set_setting(team_id, "publish_thread_title", label)
        await message.answer(
            f"Готово: расписание «{esc(team['name'])}» буду публиковать в «{esc(label)}» "
            f"({esc(chat_title or chat_id)})."
        )
        return
    if not has_console_access(message.from_user.id):
        return
    await show_teams_screen(message, message.from_user.id)


async def main():
    global BOT_USERNAME
    db.init()
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    if not ADMINS:
        log.warning(
            "ADMINS пуст — суперадминов нет: создавать команды и назначать кураторов "
            "некому. Впиши свой tg id в ADMINS в .env и перезапусти бота."
        )
    # Сеть здесь бывает нестабильна (см. deploy/README.md) — если get_me не
    # прошёл, не роняем весь процесс, а пробуем ещё несколько раз. Диплинк-
    # кнопки заработают чуть позже (username подхватится и в heartbeat_loop).
    for attempt in range(5):
        try:
            me = await bot.get_me()
            BOT_USERNAME = me.username
            break
        except Exception as e:
            log.warning("get_me не прошёл при старте (попытка %s/5): %s", attempt + 1, e)
            await asyncio.sleep(3)
    else:
        log.warning("не получил username бота при старте — диплинк-кнопки временно недоступны")
    log.info(
        "бот запущен; напоминание через %g ч. (до %s раз), фоновая проверка каждые %g мин.",
        REMIND_AFTER_HOURS, REMIND_MAX, REMIND_CHECK_MINUTES,
    )
    asyncio.create_task(background_loop())
    asyncio.create_task(checklist_loop())
    asyncio.create_task(heartbeat_loop())
    webhook_runner = webhook_worker = None
    if mirror.webhook_url() and mirror.webhook_problem():
        log.error(
            "MAX_WEBHOOK_URL невалиден: %s; используется long polling",
            mirror.webhook_problem(),
        )
    if mirror.webhook_mode():
        log.info("MAX: режим вебхука, %s", mirror.webhook_url())
        try:
            webhook_runner, webhook_worker = await mirror.start_webhook(bot)
        except Exception:
            log.exception(
                "MAX: приёмник вебхука не поднялся; перехожу на long polling"
            )
            webhook_runner = webhook_worker = None
    if webhook_runner is None:
        asyncio.create_task(mirror.poll_max(bot))
    try:
        await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT)
    finally:
        if webhook_worker:
            webhook_worker.cancel()
            try:
                await webhook_worker
            except asyncio.CancelledError:
                pass
        if webhook_runner:
            await webhook_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
