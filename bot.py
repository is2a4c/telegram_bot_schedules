"""Телеграм-бот: сам составляет расписание служений, опрашивает людей, ищет замену.

Админ работает кнопками: настроил команду и автопилот — дальше бот ведёт всё сам.
"""
import asyncio
import html
import logging
import os
import time
from pathlib import Path
from datetime import date as date_cls, datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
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
    LEARN_HALF_LIFE_DAYS,
    REMIND_AFTER_HOURS,
    REMIND_CHECK_MINUTES,
    POLLING_TIMEOUT,
    REMIND_MAX,
    REQUEST_TIMEOUT,
    ROLES,
    ROLES_BY_KEY,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("media_bot")

# Канал до Telegram здесь режется по времени жизни соединения: короткие запросы
# проходят, а долгие обрываются. Поэтому свой таймаут и короткий long polling.
session = AiohttpSession(timeout=REQUEST_TIMEOUT)
bot = Bot(BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

HEARTBEAT = Path(os.getenv("HEARTBEAT_FILE", "/opt/media_bot/heartbeat"))

MENU_TEXT = (
    "<b>Медиа-расписание</b>\n\n"
    "Тут собирается расписание служений. Настрой команду и автопилот — "
    "дальше я сам соберу расписание, спрошу каждого и напомню молчунам."
)

HOWTO = (
    "<b>Как это работает</b>\n\n"
    "1. <b>Команда</b> — добавь людей и назначь каждому служения: "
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


def esc(text) -> str:
    """Экранировать имя/ник: у людей в Telegram встречаются < > &."""
    return html.escape(str(text or ""), quote=False)


def is_admin(user_id: int) -> bool:
    return not ADMINS or user_id in ADMINS


def ask_keyboard(assignment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Смогу", callback_data=f"ans:{assignment_id}:yes"),
        InlineKeyboardButton(text="❌ Не смогу", callback_data=f"ans:{assignment_id}:no"),
    ]])


async def notify_admins(text: str, markup=None):
    """Написать всем админам; недоступность одного не мешает остальным."""
    for admin_id in ADMINS:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
        except Exception as e:
            log.warning("не отправил админу %s: %s", admin_id, e)


# ---------- опрос людей ----------

async def ask_person(assignment_id: int) -> bool:
    """Спросить назначенного человека, сможет ли он служить. True — сообщение ушло."""
    a = db.get_assignment(assignment_id)
    if not a or not a["person_id"]:
        return False
    role = ROLES_BY_KEY[a["role"]]
    if not a["tg_id"]:
        await notify_admins(
            f"⚠️ {esc(a['name'])} не нажимал «Старт» у бота — спроси его сам "
            f"про «{role.title}» на {scheduler.human_date(a['date'])}."
        )
        return False
    text = (
        f"Привет, {esc(a['name'])}! 🙌\n\n"
        f"На <b>{scheduler.human_date(a['date'])}</b> тебя ставим на служение: "
        f"{role.emoji} <b>{role.title}</b>.\n\nСможешь послужить?"
    )
    try:
        await bot.send_message(a["tg_id"], text, reply_markup=ask_keyboard(assignment_id))
    except Exception as e:
        log.warning("не отправил %s: %s", a["name"], e)
        await notify_admins(
            f"⚠️ Не смог написать {esc(a['name'])} — скорее всего, он не нажимал «Старт». "
            "Спроси его сам."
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
        await cb.answer("Это не твой вопрос 🙂", show_alert=True)
        return
    if a["status"] != "pending":
        await cb.answer("Ты уже отвечал на этот вопрос", show_alert=True)
        return

    role = ROLES_BY_KEY[a["role"]]
    human = scheduler.human_date(a["date"])

    if verdict == "yes":
        db.set_assignment_status(a["id"], "confirmed")
        db.add_signal("confirm", a["person_id"], a["role"], a["date"])
        await cb.message.edit_text(
            f"{cb.message.html_text}\n\n✅ Записал: ты служишь <b>{role.title}</b> {human}. Спасибо!"
        )
        await notify_admins(f"✅ {esc(a['name'])} подтвердил «{role.title}» на {human}.")
        await cb.answer()
        return

    db.set_assignment_status(a["id"], "declined")
    db.add_decline(a["schedule_id"], a["person_id"], a["role"])
    db.add_signal("decline", a["person_id"], a["role"], a["date"])
    await cb.message.edit_text(
        f"{cb.message.html_text}\n\n❌ Понял, {human} тебя не ставим. Найду замену."
    )
    await cb.answer()

    replacement_id = scheduler.find_replacement(a["schedule_id"], a["role"], a["date"])
    if replacement_id is None:
        db.put_assignment(a["schedule_id"], a["role"], a["slot"], None, "vacant")
        await notify_admins(
            f"🚨 {esc(a['name'])} не может «{role.title}» на {human}, "
            "а замены среди умеющих нет. Нужно решить вручную.",
            markup=kb.open_schedule(a["date"]),
        )
        return

    db.put_assignment(a["schedule_id"], a["role"], a["slot"], replacement_id, "pending")
    new_a = next(
        x for x in db.assignments_of(a["schedule_id"])
        if x["role"] == a["role"] and x["slot"] == a["slot"]
    )
    person = db.get_person(replacement_id)
    await notify_admins(
        f"🔄 {esc(a['name'])} не может «{role.title}» на {human}. "
        f"Спрашиваю {esc(person['name'])}."
    )
    await ask_person(new_a["id"])


# ---------- напоминания ----------

async def send_reminder(a) -> bool:
    role = ROLES_BY_KEY[a["role"]]
    human = scheduler.human_date(a["date"])
    left = (date_cls.fromisoformat(a["date"]) - date_cls.today()).days
    when = "уже завтра" if left == 1 else ("сегодня" if left == 0 else f"через {left} дн.")
    text = (
        f"{esc(a['name'])}, напоминаю про вопрос 🙏\n\n"
        f"<b>{human}</b> ({when}) тебя ставим на {role.emoji} <b>{role.title}</b>.\n"
        "Ответь, пожалуйста — если не сможешь, я успею найти замену."
    )
    try:
        await bot.send_message(a["tg_id"], text, reply_markup=ask_keyboard(a["id"]))
    except Exception as e:
        log.warning("напоминание не ушло %s: %s", a["name"], e)
        return False
    db.mark_reminded(a["id"], datetime.now().isoformat(timespec="seconds"))
    if a["remind_count"] + 1 >= REMIND_MAX:
        await notify_admins(
            f"🔔 {esc(a['name'])} молчит про «{role.title}» на {human} "
            f"после {REMIND_MAX} напоминани(й). Дальше не тревожу — стоит спросить лично."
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
    while True:
        try:
            await bot.get_me()
            HEARTBEAT.write_text(str(int(time.time())))
        except Exception as e:
            log.warning("сердцебиение не прошло: %s", e)
        await asyncio.sleep(60)


async def background_loop():
    """Напоминания и автопилот."""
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
async def cmd_start(message: Message):
    u = message.from_user
    row = db.link_person(u.id, u.username, u.first_name)
    if row:
        db.update_identity(row["id"], u.first_name, u.username)
    if is_admin(u.id):
        # админ тоже может служить — привязали выше, дальше показываем меню
        await message.answer(MENU_TEXT, reply_markup=kb.main_menu())
        return
    if row:
        row = db.get_person(row["id"])
        names = ", ".join(
            ROLES_BY_KEY[s["role"]].title for s in db.skills_of(row["id"])
            if s["role"] in ROLES_BY_KEY
        )
        await message.answer(
            f"Привет, {esc(row['name'])}! Я тебя записал.\n"
            f"Твои служения: {names or 'пока не назначены'}.\n\n"
            "Когда будет расписание — напишу и спрошу, сможешь ли ты."
        )
    else:
        await message.answer(
            "Привет! Я бот расписаний медиа-служения.\n"
            "Тебя пока нет в списке — попроси администратора добавить."
        )


@dp.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.message.edit_text(MENU_TEXT, reply_markup=kb.main_menu())
    await cb.answer()


@dp.callback_query(F.data == "howto")
async def cb_howto(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.message.edit_text(
        HOWTO,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]),
    )
    await cb.answer()


@dp.callback_query(F.data == "learn")
async def cb_learn(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.message.edit_text(learned_text(), reply_markup=kb.learned_menu())
    await cb.answer()


@dp.callback_query(F.data.startswith("learn:forget"))
async def cb_forget(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    if cb.data.endswith(":yes"):
        db.clear_signals()
        await cb.message.edit_text(learned_text(), reply_markup=kb.learned_menu())
        await cb.answer("Забыл. Составляю с чистого листа.")
        return
    await cb.message.edit_text(
        "Точно забыть все правки, на которых я учился?\n"
        "Расписания и люди останутся, сотрутся только предпочтения.",
        reply_markup=kb.forget_confirm(),
    )
    await cb.answer()


@dp.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


def learned_text() -> str:
    """Что бот вынес из правок оператора — человеческим языком."""
    summary = scheduler.learned_summary()
    recent = db.recent_schedules(5, "2100-01-01")
    since = recent[-1]["date"] if recent else date_cls.today().isoformat()
    edits = db.manual_edits_count(since)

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
    hints = scheduler.promotion_hints()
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

ROSTER_TEXT = (
    "<b>Кто в команде</b>\nВыбери человека, чтобы назначить служения.\n"
    "<i>* — подмена</i>"
)


@dp.callback_query(F.data == "list")
async def cb_list(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    if not db.all_people():
        await cb.message.edit_text(
            "Список пуст. Добавь людей: <code>/import 123456 789012</code> "
            "(их telegram id через пробел).",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]),
        )
        await cb.answer()
        return
    await cb.message.edit_text(ROSTER_TEXT, reply_markup=kb.roster())
    await cb.answer()


def person_text(person_id: int) -> str:
    p = db.get_person(person_id)
    status = "" if p["active"] else "\n\n🚫 Временно не ставим в расписание."
    return (
        f"<b>{esc(kb.label(p))}</b>\n<code>{p['tg_id'] or 'нет tg id'}</code>{status}\n\n"
        "Жми на служение, чтобы переключить: <b>—</b> → <b>основное</b> → "
        "<b>подмена</b> → <b>—</b>\n"
        "<i>Основное — из них и составляется расписание. Подмена — крайняя мера: "
        "выходит, только когда все основные заняты или отказались.</i>\n\n"
        f"Имя поправить: <code>/name {p['tg_id'] or p['id']} Имя</code>"
    )


@dp.callback_query(F.data.startswith("pp:"))
async def cb_person(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    await cb.message.edit_text(person_text(pid), reply_markup=kb.person(pid))
    await cb.answer()


@dp.callback_query(F.data.startswith("sk:"))
async def cb_skill(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    _, pid, role_key = cb.data.split(":")
    pid = int(pid)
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
    await cb.message.edit_reply_markup(reply_markup=kb.person(pid))
    await cb.answer(f"{ROLES_BY_KEY[role_key].title}: {note}")


@dp.callback_query(F.data.startswith("tg:"))
async def cb_toggle_active(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    pid = int(cb.data.split(":")[1])
    person = db.get_person(pid)
    db.set_active(pid, not person["active"])
    await cb.message.edit_text(person_text(pid), reply_markup=kb.person(pid))
    await cb.answer("Вернул в расписание" if not person["active"] else "Убрал из расписания")


@dp.callback_query(F.data == "sync")
async def cb_sync(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.answer("Спрашиваю Telegram…")
    updated = 0
    for p in db.all_people():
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
        reply_markup=kb.roster(),
    )


# ---------- добавление человека вручную ----------

class AddPerson(StatesGroup):
    waiting = State()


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


@dp.callback_query(F.data == "add")
async def cb_add(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.set_state(AddPerson.waiting)
    await cb.message.edit_text(ADD_HELP, reply_markup=kb.cancel_add())
    await cb.answer()


@dp.callback_query(F.data == "add:cancel")
async def cb_add_cancel(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.clear()
    await cb.message.edit_text(ROSTER_TEXT, reply_markup=kb.roster())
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
    if not is_admin(message.from_user.id):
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
    if tg_id and db.get_person_by_tg_id(tg_id):
        await state.clear()
        p = db.get_person_by_tg_id(tg_id)
        await message.answer(f"{esc(p['name'])} уже в команде.", reply_markup=kb.person(p["id"]))
        return
    if username:
        for p in db.all_people():
            if (p["username"] or "").lower() == username.lower():
                await state.clear()
                await message.answer(
                    f"{esc(p['name'])} уже в команде.", reply_markup=kb.person(p["id"])
                )
                return

    if tg_id:
        pid = db.add_person_by_tg_id(tg_id)
        if not name or not username:
            try:
                chat = await bot.get_chat(tg_id)
                name = name or chat.first_name or chat.title
                username = username or chat.username
            except Exception:
                pass
        db.update_identity(pid, name, username)
    else:
        pid = db.add_person(name or f"@{username}", username, [])

    await state.clear()
    p = db.get_person(pid)
    hint = ""
    if not p["tg_id"]:
        hint = (
            "\n\n⚠️ Telegram id пока нет — писать ему я не смогу, "
            "пока он не нажмёт «Старт» у бота."
        )
    await message.answer(
        f"Добавил: <b>{esc(p['name'])}</b>{hint}\n\nТеперь отметь служения.",
        reply_markup=kb.person(pid),
    )


@dp.callback_query(F.data.startswith("del:"))
async def cb_delete_person(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    parts = cb.data.split(":")
    pid = int(parts[1])
    p = db.get_person(pid)
    if not p:
        await cb.answer("Уже удалён", show_alert=True)
        return
    if len(parts) > 2 and parts[2] == "yes":
        db.delete_person(pid)
        await cb.message.edit_text(ROSTER_TEXT, reply_markup=kb.roster())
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
async def cb_sched(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.message.edit_text(
        "<b>Ближайшие служения</b>\nВыбери дату.\n"
        "<i>Дни служений настраиваются в автопилоте.</i>",
        reply_markup=kb.schedules_menu(),
    )
    await cb.answer()


def card_text(iso: str) -> str:
    s = db.get_schedule(iso)
    head = f"<b>{scheduler.human_date(iso)}</b>"
    if not s:
        return f"{head}\n\nРасписания ещё нет. Нажми «Собрать» — подберу людей сам."
    body = esc(scheduler.render(s["id"], draft=True))
    legend = "\n\n✅ подтвердил · ⏳ ждёт ответа · ❌ отказался · ⚠️ некому"
    silent = [
        f"{esc(a['name'])} — напомнил {a['remind_count']} раз(а)"
        for a in db.assignments_of(s["id"])
        if a["status"] == "pending" and a["remind_count"]
    ]
    tail = ("\n\n<b>Молчат:</b>\n" + "\n".join(silent)) if silent else ""
    return f"<pre>{body}</pre>{legend}{tail}"


async def need_schedule(cb: CallbackQuery, iso: str):
    """Достать расписание или честно сказать, что его больше нет."""
    s = db.get_schedule(iso)
    if not s:
        await cb.answer("Этого расписания уже нет — открой список заново", show_alert=True)
        await cb.message.edit_text(
            "<b>Ближайшие служения</b>\nВыбери дату.", reply_markup=kb.schedules_menu()
        )
    return s


async def show_card(cb: CallbackQuery, iso: str):
    await cb.message.edit_text(card_text(iso), reply_markup=kb.schedule_card(iso))


@dp.callback_query(F.data.startswith("sc:"))
async def cb_card(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await show_card(cb, cb.data.split(":", 1)[1])
    await cb.answer()


@dp.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    existed = db.get_schedule(iso) is not None
    scheduler.build_draft(iso, keep_confirmed=True)
    await show_card(cb, iso)
    await cb.answer("Пересобрал, подтверждённых не трогал" if existed else "Собрал")


@dp.callback_query(F.data.startswith("as:"))
async def cb_ask_all(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    s = await need_schedule(cb, iso)
    if not s:
        return
    await cb.answer("Рассылаю…")
    sent = await ask_everyone(s["id"])
    await show_card(cb, iso)
    await cb.message.answer(
        f"Спросил {sent} чел."
        + ("" if sent else " — похоже, никто не нажимал «Старт» у бота.")
    )


@dp.callback_query(F.data.startswith("rm:"))
async def cb_remind(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    s = await need_schedule(cb, iso)
    if not s:
        return
    sent = await run_reminders(s["id"])
    await cb.answer(
        f"Напомнил {sent} чел." if sent
        else f"Некому: ждём {REMIND_AFTER_HOURS:g} ч. после вопроса или лимит исчерпан.",
        show_alert=not sent,
    )


@dp.callback_query(F.data.startswith("pb:"))
async def cb_publish(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    s = await need_schedule(cb, iso)
    if not s:
        return
    text = scheduler.render(s["id"], draft=False)
    chat = db.get_setting("publish_chat")
    await cb.message.answer(text, parse_mode=None)
    if not chat:
        db.set_schedule_status(s["id"], "published")
        await cb.answer("Чат не задан — скопируй текст выше")
        return
    try:
        await bot.send_message(chat, text, parse_mode=None)
    except Exception as e:
        # статус не трогаем: расписание не опубликовано, кнопка должна остаться
        await cb.answer(f"В чат не ушло: {e}", show_alert=True)
        return
    db.set_schedule_status(s["id"], "published")
    await cb.answer("Отправил в чат")


@dp.callback_query(F.data.startswith("dl:"))
async def cb_delete(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    s = db.get_schedule(iso)
    if s:
        db.delete_schedule(s["id"])
    await cb.message.edit_text(
        "<b>Ближайшие служения</b>\nВыбери дату.", reply_markup=kb.schedules_menu()
    )
    await cb.answer("Удалил")


# ---------- ручная замена ----------

@dp.callback_query(F.data.startswith("ch:"))
async def cb_change(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    iso = cb.data.split(":", 1)[1]
    if not await need_schedule(cb, iso):
        return
    await cb.message.edit_text(
        f"<b>{scheduler.human_date(iso)}</b>\nКого меняем?",
        reply_markup=kb.slots_menu(iso),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("cs:"))
async def cb_change_slot(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    _, iso, role_key, slot = cb.data.split(":")
    s = await need_schedule(cb, iso)
    if not s:
        return
    exclude = db.busy_people(s["id"])
    candidates = scheduler.rank_candidates(role_key, iso, exclude)
    await cb.message.edit_text(
        f"<b>{ROLES_BY_KEY[role_key].title}</b> на {scheduler.human_date(iso)}\n"
        "Кого поставить? Я сразу спрошу его.\n<i>* — подмена</i>",
        reply_markup=kb.candidates_menu(iso, role_key, int(slot), candidates),
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("cp:"))
async def cb_change_person(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    _, iso, role_key, slot, pid = cb.data.split(":")
    s = await need_schedule(cb, iso)
    if not s:
        return
    slot, pid = int(slot), int(pid)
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
        await show_card(cb, iso)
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
    await show_card(cb, iso)
    await cb.answer("Поставил и спросил" if ok else "Поставил, но написать не смог")


# ---------- автопилот ----------

def auto_text() -> str:
    days = db.service_days()
    days_text = ", ".join(kb.WEEKDAYS_FULL[d] for d in days) if days else "не выбраны"
    state = "включён ✅" if db.get_flag("auto_enabled") else "выключен"
    return (
        f"<b>Автопилот {state}</b>\n\n"
        f"Служения: {days_text}.\n"
        f"За {db.get_int('lead_days')} дн. до служения я сам соберу расписание "
        "и спрошу каждого.\n"
        f"За {db.get_int('publish_hours')} ч. до начала — "
        + ("опубликую сам." if db.get_flag("auto_publish") else "спрошу тебя, публиковать ли.")
        + "\n\nНажимай на строки, чтобы менять."
    )


@dp.callback_query(F.data == "auto")
async def cb_auto(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    await cb.message.edit_text(auto_text(), reply_markup=kb.auto_menu())
    await cb.answer()


@dp.callback_query(F.data.startswith("a:"))
async def cb_auto_set(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    parts = cb.data.split(":")
    what = parts[1]
    value = parts[2] if len(parts) > 2 else None

    if what == "toggle":
        new = not db.get_flag("auto_enabled")
        if new and not db.service_days():
            await cb.answer("Сначала выбери дни служений", show_alert=True)
            return
        db.set_setting("auto_enabled", 1 if new else 0)
        await cb.message.edit_text(auto_text(), reply_markup=kb.auto_menu())
        await cb.answer("Автопилот включён" if new else "Автопилот выключен")
        if new:
            await auto.tick()
        return

    if what == "days" and value is None:
        await cb.message.edit_text(
            "<b>Дни служений</b>\nОтметь дни, когда бывает служение.",
            reply_markup=kb.days_menu(),
        )
        await cb.answer()
        return

    if what == "day":
        chosen = set(db.service_days())
        chosen.symmetric_difference_update({int(value)})
        db.set_setting("service_days", ",".join(str(x) for x in sorted(chosen)))
        await cb.message.edit_reply_markup(reply_markup=kb.days_menu())
        await cb.answer()
        return

    if what == "lead" and value is None:
        await cb.message.edit_text(
            "<b>За сколько дней собирать расписание</b>\n"
            "Чем раньше — тем больше времени найти замену.",
            reply_markup=kb.choice_menu("lead", [2, 3, 4, 5, 7, 10], db.get_int("lead_days"), "дн."),
        )
        await cb.answer()
        return

    if what == "lead":
        db.set_setting("lead_days", int(value))
        await cb.message.edit_text(auto_text(), reply_markup=kb.auto_menu())
        await cb.answer(f"Буду собирать за {value} дн.")
        return

    if what == "hours" and value is None:
        await cb.message.edit_text(
            "<b>За сколько часов до служения публиковать</b>",
            reply_markup=kb.choice_menu(
                "hours", [3, 6, 12, 24, 36, 48], db.get_int("publish_hours"), "ч."
            ),
        )
        await cb.answer()
        return

    if what == "hours":
        db.set_setting("publish_hours", int(value))
        await cb.message.edit_text(auto_text(), reply_markup=kb.auto_menu())
        await cb.answer(f"Публикация за {value} ч.")
        return

    if what == "pub":
        new = not db.get_flag("auto_publish")
        if new and not db.get_setting("publish_chat"):
            await cb.answer("Сначала задай чат для публикации", show_alert=True)
            return
        db.set_setting("auto_publish", 1 if new else 0)
        await cb.message.edit_text(auto_text(), reply_markup=kb.auto_menu())
        await cb.answer("Буду публиковать сам" if new else "Буду спрашивать тебя")
        return

    if what == "chat":
        await cb.message.edit_text(
            "<b>Чат для публикации</b>\n\n"
            "Добавь меня в чат, где висит расписание, и отправь там команду "
            "<code>/here</code> — я запомню этот чат.\n\n"
            "Чтобы убрать чат, отправь мне <code>/here</code> здесь, в личке.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back("auto")]]),
        )
        await cb.answer()
        return


@dp.message(Command("here"))
async def cmd_here(message: Message):
    if not is_admin(message.from_user.id):
        return
    if message.chat.type == "private":
        db.set_setting("publish_chat", "")
        db.set_setting("publish_chat_title", "")
        await message.answer("Убрал чат публикации. Буду показывать расписание тут.")
        return
    db.set_setting("publish_chat", message.chat.id)
    db.set_setting("publish_chat_title", message.chat.title or str(message.chat.id))
    await message.answer("Запомнил: расписание буду публиковать сюда.")


# ---------- служебные команды ----------

@dp.message(Command("import"))
async def cmd_import(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    ids = [t for t in (command.args or "").replace(",", " ").split() if t.lstrip("-").isdigit()]
    if not ids:
        await message.answer("Формат: /import 5389372901 1690221568 …")
        return
    for raw in ids:
        pid = db.add_person_by_tg_id(int(raw))
        try:
            chat = await bot.get_chat(int(raw))
            db.update_identity(pid, chat.first_name or chat.title, chat.username)
        except Exception:
            pass
    await message.answer(f"Добавил {len(ids)} чел.", reply_markup=kb.roster())


@dp.message(Command("name"))
async def cmd_name(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) != 2:
        await message.answer("Формат: /name 5389372901 Данил")
        return
    key, new_name = args
    person = None
    if key.lstrip("-").isdigit():
        person = db.get_person_by_tg_id(int(key)) or db.get_person(int(key))
    if not person:
        rows = db.find_people(key.lstrip("@"))
        person = rows[0] if rows else None
    if not person:
        await message.answer("Не нашёл человека.")
        return
    db.rename(person["id"], new_name)
    await message.answer(f"Теперь это <b>{esc(new_name)}</b>.", reply_markup=kb.roster())


@dp.message(Command("help"))
async def cmd_help(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Я напишу тебе, когда нужно будет послужить 🙂")
        return
    await message.answer(HOWTO, reply_markup=kb.main_menu())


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
    log.exception("ошибка при обработке апдейта: %s", exc)
    return True


@dp.message(F.chat.type == "private")
async def fallback(message: Message):
    if is_admin(message.from_user.id):
        await message.answer(MENU_TEXT, reply_markup=kb.main_menu())


async def main():
    db.init()
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")
    log.info(
        "бот запущен; напоминание через %g ч. (до %s раз), фоновая проверка каждые %g мин.",
        REMIND_AFTER_HOURS, REMIND_MAX, REMIND_CHECK_MINUTES,
    )
    asyncio.create_task(background_loop())
    asyncio.create_task(heartbeat_loop())
    await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT)


if __name__ == "__main__":
    asyncio.run(main())
