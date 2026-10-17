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
import time
from pathlib import Path
from datetime import date as date_cls, datetime, timedelta
from typing import Optional, Union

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
    Message,
)

import auto
import db
import keyboards as kb
import scheduler
from config import (
    ADMINS,
    BOT_TOKEN,
    DEFAULT_ROLES,
    LEARN_HALF_LIFE_DAYS,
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

TEAMS_INTRO = (
    "<b>Медиа-расписание</b>\n\n"
    "Выбери команду — внутри её карточки «📋 Расписания», «👥 Люди» и "
    "«🤖 Автопилот» работают с ней."
)

HOWTO = (
    "<b>Как это работает</b>\n\n"
    "1. <b>Команда</b> — люди подтягиваются сами из привязанной телеграм-группы "
    "(добавь меня туда админом), либо добавляй вручную. Каждому назначь служения: "
    "<b>основное</b> (ставим в первую очередь) и <b>подмена</b> (умеет, зовём при нехватке).\n"
    "2. <b>Автопилот</b> — выбери дни служений и за сколько дней собирать расписание.\n"
    "3. Дальше я сам: составляю расписание из основных так, чтобы нагрузка "
    "делилась поровну и никто не служил два раза подряд, пишу каждому «сможешь?», "
    f"через {REMIND_AFTER_HOURS:g} ч. молчания напоминаю "
    f"(до {REMIND_MAX} раз), на отказ ищу замену среди умеющих.\n"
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


def has_console_access(user_id: int) -> bool:
    if is_superadmin(user_id):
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
    text = "<b>Команд пока нет</b>\nСоздай первую, чтобы начать." if (not teams and su) else TEAMS_INTRO
    markup = kb.teams_menu(teams, su)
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


def ask_keyboard(assignment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Смогу", callback_data=f"ans:{assignment_id}:yes"),
        InlineKeyboardButton(text="❌ Не смогу", callback_data=f"ans:{assignment_id}:no"),
    ]])


async def notify_team(team_id: int, text: str, markup=None, role: Optional[str] = None):
    """Написать куратору команды и всем суперадминам (а если событие про
    конкретную роль — ещё и её кураторам); недоступность одного не мешает остальным."""
    team = db.get_team(team_id)
    recipients = set(ADMINS)
    if team and team["curator_tg_id"]:
        recipients.add(team["curator_tg_id"])
    if role:
        recipients.update(db.role_curators(team_id, role))
    for admin_id in recipients:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
        except Exception as e:
            log.warning("не отправил %s: %s", admin_id, e)


def publish_kwargs(team_id: int) -> dict:
    """message_thread_id для publish_chat, если это конкретная тема форума."""
    thread_id = db.get_setting(team_id, "publish_thread_id")
    return {"message_thread_id": int(thread_id)} if thread_id else {}


# ---------- опрос людей ----------

async def ask_person(assignment_id: int) -> bool:
    """Спросить назначенного человека, сможет ли он служить. True — сообщение ушло."""
    a = db.get_assignment(assignment_id)
    if not a or not a["person_id"]:
        return False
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
        await bot.send_message(a["tg_id"], text, reply_markup=ask_keyboard(assignment_id))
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


async def ask_everyone(schedule_id: int) -> int:
    sent = 0
    for a in db.assignments_of(schedule_id):
        if a["status"] == "pending" and a["person_id"]:
            if await ask_person(a["id"]):
                sent += 1
            await asyncio.sleep(0.05)
    db.set_schedule_status(schedule_id, "polling")
    return sent


@dp.callback_query(F.data.startswith("ans:"))
async def on_answer(cb: CallbackQuery):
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
        db.set_assignment_status(a["id"], "confirmed")
        db.add_signal("confirm", a["person_id"], a["role"], a["date"])
        await cb.message.edit_text(
            f"{cb.message.html_text}\n\n✅ Записал: ты служишь <b>{title}</b> {human}. Спасибо!"
        )
        await notify_team(
            a["team_id"], f"✅ {esc(a['name'])} подтвердил «{title}» на {human}.", role=a["role"]
        )
        await cb.answer()
        return

    db.set_assignment_status(a["id"], "declined")
    db.add_decline(a["schedule_id"], a["person_id"], a["role"])
    db.add_signal("decline", a["person_id"], a["role"], a["date"])
    await cb.message.edit_text(
        f"{cb.message.html_text}\n\n❌ Понял, {human} тебя не ставим. Найду замену."
    )
    await cb.answer()

    replacement_id = scheduler.find_replacement(a["schedule_id"], a["role"], a["slot"], a["date"])
    if replacement_id is None:
        db.put_assignment(a["schedule_id"], a["role"], a["slot"], None, "vacant")
        await notify_team(
            a["team_id"],
            f"🚨 {esc(a['name'])} не может «{title}» на {human}, "
            "а замены среди умеющих нет. Нужно решить вручную.",
            markup=kb.open_schedule(a["team_id"], a["date"]),
            role=a["role"],
        )
        return

    db.put_assignment(a["schedule_id"], a["role"], a["slot"], replacement_id, "pending")
    new_a = next(
        x for x in db.assignments_of(a["schedule_id"])
        if x["role"] == a["role"] and x["slot"] == a["slot"]
    )
    person = db.get_person(replacement_id)
    await notify_team(
        a["team_id"],
        f"🔄 {esc(a['name'])} не может «{title}» на {human}. Спрашиваю {esc(person['name'])}.",
        role=a["role"],
    )
    await ask_person(new_a["id"])


# ---------- напоминания ----------

async def send_reminder(a) -> bool:
    role = db.role_by_key(a["team_id"], a["role"])
    title = role.title if role else a["role"]
    emoji = role.emoji if role else ""
    human = scheduler.human_date(a["date"])
    left = (date_cls.fromisoformat(a["date"]) - date_cls.today()).days
    when = "уже завтра" if left == 1 else ("сегодня" if left == 0 else f"через {left} дн.")
    text = (
        f"{esc(a['name'])}, напоминаю про вопрос 🙏\n\n"
        f"<b>{human}</b> ({when}) тебя ставим на {emoji} <b>{title}</b>.\n"
        "Ответь, пожалуйста — если не сможешь, я успею найти замену."
    )
    try:
        await bot.send_message(a["tg_id"], text, reply_markup=ask_keyboard(a["id"]))
    except Exception as e:
        log.warning("напоминание не ушло %s: %s", a["name"], e)
        return False
    db.mark_reminded(a["id"], datetime.now().isoformat(timespec="seconds"))
    if a["remind_count"] + 1 >= REMIND_MAX:
        await notify_team(
            a["team_id"],
            f"🔔 {esc(a['name'])} молчит про «{title}» на {human} "
            f"после {REMIND_MAX} напоминани(й). Дальше не тревожу — стоит спросить лично.",
            role=a["role"],
        )
    return True


async def run_reminders(schedule_id: int = None) -> int:
    now = datetime.now()
    rows = db.pending_reminders(
        now.isoformat(timespec="seconds"),
        (now - timedelta(hours=REMIND_AFTER_HOURS)).isoformat(timespec="seconds"),
        date_cls.today().isoformat(),
        REMIND_MAX,
    )
    if schedule_id is not None:
        rows = [r for r in rows if r["schedule_id"] == schedule_id]
    sent = 0
    for a in rows:
        if await send_reminder(a):
            sent += 1
        await asyncio.sleep(0.05)
    return sent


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

@dp.message(Command("start", "menu"))
async def cmd_start(message: Message, state: FSMContext, command: CommandObject = None):
    if message.chat.type in ("group", "supergroup"):
        await handle_group_start(message, command)
        return
    u = message.from_user
    row = db.link_person(u.id, u.username, u.first_name)
    if row:
        db.update_identity(row["id"], u.first_name, u.username)
    if has_console_access(u.id):
        await show_teams_screen(message, u.id)
        return
    if row:
        row = db.get_person(row["id"])
        names = ", ".join(
            role.title for role in (
                db.role_by_key(row["team_id"], s["role"]) for s in db.skills_of(row["id"])
            ) if role
        )
        await message.answer(
            f"Привет, {esc(row['name'])}! Я тебя записал.\n"
            f"Твои служения: {names or 'пока не назначены'}.\n\n"
            "Когда будет расписание — напишу и спрошу, сможешь ли ты."
        )
    else:
        await message.answer(
            "Привет! Я бот расписаний медиа-служения.\n"
            "Тебя пока нет в списке — попроси куратора добавить."
        )


@dp.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    if not has_console_access(cb.from_user.id):
        return
    await state.set_state(None)  # цель отмены TeamForm — не оставлять висящее ожидание текста
    await show_teams_screen(cb, cb.from_user.id)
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
                [kb.btn("➕ Добавить человека", "add")], [kb.back(f"tm:{team_id}")],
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
    status = "" if p["active"] else "\n\n🚫 Временно не ставим в расписание."
    return (
        f"<b>{esc(kb.label(p))}</b>\n<code>{p['tg_id'] or 'нет tg id'}</code>{status}\n\n"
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
    silent = [
        f"{esc(a['name'])} — напомнил {a['remind_count']} раз(а)"
        for a in db.assignments_of(s["id"])
        if a["status"] == "pending" and a["remind_count"]
    ]
    tail = ("\n\n<b>Молчат:</b>\n" + "\n".join(silent)) if silent else ""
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
        + ("" if sent else " — похоже, никто не нажимал «Старт» у бота.")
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
        await show_card(cb, team_id, iso)
        await cb.answer("Оставил пустым")
        return
    if was != pid:
        db.add_signal("manual_add", pid, role_key, iso)
    db.put_assignment(s["id"], role_key, slot, pid, "pending")
    a = next(
        x for x in db.assignments_of(s["id"])
        if x["role"] == role_key and x["slot"] == slot
    )
    ok = await ask_person(a["id"])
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
    if s and s["status"] not in {"draft", "reserved"} and status == "pending":
        a = next(a for a in db.assignments_of(sid) if a["role"] == role_key and a["slot"] == slot)
        await ask_person(a["id"])
    await show_card(cb, team_id, iso)
    await cb.answer("Место забронировано")


# ---------- автопилот ----------

def auto_text(team_id: int) -> str:
    days = db.service_days(team_id)
    days_text = ", ".join(kb.WEEKDAYS_FULL[d] for d in days) if days else "не выбраны"
    status = "включён ✅" if db.get_flag(team_id, "auto_enabled") else "выключен"
    return (
        f"<b>Автопилот {status}</b>\n\n"
        f"Служения: {days_text}.\n"
        f"За {db.get_int(team_id, 'lead_days')} дн. до служения я сам соберу расписание "
        "и спрошу каждого.\n"
        f"За {db.get_int(team_id, 'publish_hours')} ч. до начала — "
        + ("опубликую сам." if db.get_flag(team_id, "auto_publish") else "спрошу тебя, публиковать ли.")
        + "\n\nНажимай на строки, чтобы менять."
    )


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
    в группе и обычное «добавление» через диплинк не генерирует событий."""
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
    return (
        f"<b>{esc(team['name'])}</b>\n\n"
        f"Группа: {group}\nКуратор: {curator}"
    )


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
        reply_markup=kb.team_card(team_id, True),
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
            text, reply_markup=kb.team_card(team_id, is_superadmin(uid), full=scope is None)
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

    if action == "group":
        if not can_manage(team_id, cb.from_user.id):
            return
        username = await ensure_bot_username()
        if not username:
            await cb.message.edit_text(
                "Бот ещё подключается к Telegram — попробуй эту кнопку через "
                "полминуты.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back(f"tm:{team_id}")]]),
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
                [kb.back(f"tm:{team_id}")],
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
        reply_markup=kb.team_card(team_id, True),
    )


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


# ---------- служебные команды ----------

@dp.message(Command("help"))
async def cmd_help(message: Message):
    if not has_console_access(message.from_user.id):
        await message.answer("Я напишу тебе, когда нужно будет послужить 🙂")
        return
    await message.answer(HOWTO, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]))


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
    asyncio.create_task(heartbeat_loop())
    await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT)


if __name__ == "__main__":
    asyncio.run(main())
