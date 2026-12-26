"""Общие команды, обучение, привязка групп, обработка ошибок и fallback."""
import asyncio
import logging
import time
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardMarkup, Message

import app
import db
import keyboards as kb
import scheduler
from access import (
    accessible_teams, can_manage, can_publish, esc, has_console_access,
    is_superadmin, require_team, safe_edit, show_teams_screen,
)
from app import bot
from assignments import try_text_confirmation
from config import LEARN_HALF_LIFE_DAYS
from notifications import local_now

log = logging.getLogger("media_bot")
router = Router()
group_router = Router()
fallback_router = Router()

HOWTO = (
    "<b>Как это работает</b>\n\n"
    "1. <b>Команда</b> — отметь навыки: кто ответственный (✅), кто на стажировке (🌱). "
    "Бот подтянет людей из привязанной группы.\n"
    "2. <b>Автопилот всегда включён</b> — в настройках укажи день недели служения, "
    "время начала и чат публикации. Бот ведёт <b>только ближайшее служение</b>: "
    "будущие даты и брони на будущее сам не трогает.\n"
    "3. Бот ставит <b>тех, кто дольше не служил</b>, и бережёт от частых серий подряд. "
    "Если ответственных не хватает — повышает свободного стажёра этой роли.\n"
    "4. Под постом расписания всегда есть кнопки <b>«🙋 Могу служить»</b> и <b>«🧹 Могу на уборку»</b> — "
    "откликнуться можно прямо в чате, даже если личка у бота закрыта. Бот пришлёт в личку, если сможет.\n"
    "5. Любое изменение сразу обновляет <b>тот же самый пост</b> везде, где он опубликован. "
    "Никаких новых постов вместо старого.\n"
    "6. <b>Уборка после служения</b>: в первую очередь бот зовёт тех, кто сегодня служит "
    "и давно не убирался, в последнюю — тех, кто сегодня не служит.\n"
    "7. <b>📊 Лист</b> в карточке служения показывает, кто сегодня занят, а кто свободен, "
    "и обновляется сам."
)


def personal_priority_text(team_id: int, person_id: int) -> str:
    gap = db.service_gaps(team_id, local_now().date().isoformat()).get(person_id, 0)
    if gap:
        return f"{scheduler.missed_services_text(gap)} Ты в приоритете на ближайшее расписание."
    return "Ты в очереди после тех, кто не служил дольше тебя."


@router.message(Command("start", "menu"))
async def cmd_start(message: Message, state: FSMContext, command: CommandObject = None):
    if message.chat.type in ("group", "supergroup"):
        await handle_group_start(message, command)
        return
    await state.clear()
    u = message.from_user
    clear_pending_for_user(u.id)
    row = None
    link_failed = False
    try:
        row = db.link_person(u.id, u.username, u.first_name)
        if row:
            db.update_identity(row["id"], u.first_name, u.username)
            row = db.get_person(row["id"])
    except Exception as e:
        log.exception("не смог привязать человека при /start (%s): %s", u.id, e)
        link_failed = True
        await message.answer(
            "Привет! Не получилось связать твой аккаунт с карточкой в списке — "
            "попробуй /start ещё раз через минуту или напиши куратору."
        )
    if db.is_editor(u.id):
        db.add_editor(u.id, u.first_name, u.username)
    if has_console_access(u.id):
        await show_teams_screen(message, u.id)
        return
    if row:
        names = ", ".join(
            role.title for role in (
                db.role_by_key(row["team_id"], s["role"]) for s in db.skills_of(row["id"])
            ) if role
        )
        await message.answer(
            f"Привет, {esc(row['name'])}! Я тебя узнал.\n"
            f"Твои служения: {esc(names or 'пока не назначены')}.\n"
            f"{personal_priority_text(row['team_id'], row['id'])}\n\n"
            "Отвечать можно кнопками под постом расписания в чате или мне сюда — как удобнее."
        )
    elif not link_failed:
        await message.answer(
            "Привет! Я бот расписаний медиа-служения.\n"
            "Тебя пока нет в списке команды — попроси куратора добавить тебя, либо откликайся кнопками «🙋 Могу служить» и «🧹 Могу на уборку» прямо под постом "
            "расписания в общем чате — личка боту не обязательна. "
            "Чтобы я знал твоё имя, попроси куратора добавить тебя в команду."
        )


@router.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    if not has_console_access(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    clear_pending_for_user(cb.from_user.id)
    await show_teams_screen(cb, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "pub")
async def cb_publications(cb: CallbackQuery):
    uid = cb.from_user.id
    if not can_publish(uid):
        await cb.answer()
        return
    await safe_edit(cb, "<b>📢 Публикации</b>\n\nПосты с трансляциями в Telegram и MAX.", kb.publications_menu(is_superadmin(uid)))
    await cb.answer()


@router.callback_query(F.data == "howto")
async def cb_howto(cb: CallbackQuery):
    if not has_console_access(cb.from_user.id):
        await cb.answer()
        return
    await safe_edit(cb, HOWTO, InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]))
    await cb.answer()


@router.callback_query(F.data == "learn")
async def cb_learn(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await safe_edit(cb, learned_text(team_id), kb.learned_menu(team_id))
    await cb.answer()


@router.callback_query(F.data.startswith("learn:forget"))
async def cb_forget(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    if cb.data.endswith(":yes"):
        db.clear_signals(team_id)
        await safe_edit(cb, learned_text(team_id), kb.learned_menu(team_id))
        await cb.answer("Забыл. Составляю с чистого листа.")
        return
    await safe_edit(
        cb,
        "Точно забыть все правки, на которых я учился?\nРасписания и люди останутся.",
        kb.forget_confirm(),
    )
    await cb.answer()


def learned_text(team_id: int) -> str:
    summary = scheduler.learned_summary(team_id)
    recent = db.recent_schedules(team_id, 5, "2100-01-01")
    since = recent[-1]["date"] if recent else local_now().date().isoformat()
    edits = db.manual_edits_count(team_id, since)

    head = "<b>🧠 Чему я научился</b>\n\n"
    if recent:
        head += (
            f"За последние {len(recent)} расписаний ты менял мой выбор <b>{edits}</b> раз(а).\n"
            + ("Похоже, попадаю 🙂\n" if edits == 0 else "Учитываю это дальше.\n")
        )
    if not summary:
        return head + "\nПока предпочтений нет. Правь слоты в карточке служения — я учту."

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
    lines.append(
        "\n<i>Свежие правки весят больше старых: через "
        f"{int(LEARN_HALF_LIFE_DAYS)} дней вес падает вдвое.</i>"
    )
    return "\n".join(lines)


@router.message(Command("help"))
async def cmd_help(message: Message):
    uid = message.from_user.id
    if not has_console_access(uid):
        await message.answer("Когда нужно будет послужить, откликнуться можно кнопками под постом расписания в чате — писать мне в личку не нужно.")
        return
    if db.is_editor(uid) and not is_superadmin(uid) and not accessible_teams(uid):
        await message.answer(
            "Ты редактор каналов. Открой /menu → «📢 Пост в каналы» и пришли ссылку на трансляцию — "
            "опубликую её в Telegram и MAX."
        )
        return
    await message.answer(HOWTO, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]))


async def ensure_bot_username() -> Optional[str]:
    if app.BOT_USERNAME:
        return app.BOT_USERNAME
    try:
        me = await asyncio.wait_for(bot.get_me(), timeout=5)
        app.BOT_USERNAME = me.username
    except Exception as e:
        log.warning("не смог получить username бота для диплинка: %s", e)
    return app.BOT_USERNAME or None


def group_link_url(kind: str, team_id: int, username: str) -> str:
    return f"https://t.me/{username}?startgroup={kind}_{team_id}"


PENDING_GROUP_LINK: dict = {}
PENDING_TOPIC_PICK: dict = {}
PENDING_TOPIC_NAME: dict = {}
_pending_ts: dict[tuple[str, int], float] = {}
_PENDING_TTL_SEC = 1800.0


def note_pending(kind: str, user_id: int):
    _pending_ts[(kind, user_id)] = time.monotonic()


def _pending_alive(kind: str, user_id: int) -> bool:
    key = (kind, user_id)
    ts = _pending_ts.get(key)
    if ts is None:
        # Запись выставлена напрямую (например из теста или старого хендлера) — считаем свежей
        note_pending(kind, user_id)
        return True
    if time.monotonic() - ts > _PENDING_TTL_SEC:
        _pending_ts.pop(key, None)
        PENDING_GROUP_LINK.pop(user_id, None)
        PENDING_TOPIC_PICK.pop(user_id, None)
        PENDING_TOPIC_NAME.pop(user_id, None)
        return False
    return True


def clear_pending_for_user(user_id: int):
    PENDING_GROUP_LINK.pop(user_id, None)
    PENDING_TOPIC_PICK.pop(user_id, None)
    PENDING_TOPIC_NAME.pop(user_id, None)
    for kind in ("group", "topic_pick", "topic_name"):
        _pending_ts.pop((kind, user_id), None)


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
            f"«{esc(team['name'])}». Бот будет собирать людей из неё."
        )
    db.set_setting(team_id, "publish_chat", chat_id)
    db.set_setting(team_id, "publish_chat_title", chat_title or str(chat_id))
    db.set_setting(team_id, "publish_thread_id", "")
    db.set_setting(team_id, "publish_thread_title", "")
    return f"Готово: расписание «{esc(team['name'])}» буду публиковать сюда."


async def _finish_group_pending(
    actor_id: int, kind: str, team_id: int, chat_id: int, chat_title: Optional[str], is_forum: bool
):
    if not can_manage(team_id, actor_id):
        clear_pending_for_user(actor_id)
        try:
            await bot.send_message(actor_id, "Привязка отменена: у тебя больше нет прав куратора этой команды.")
        except Exception:
            pass
        return
    if kind == "pub" and is_forum:
        PENDING_GROUP_LINK.pop(actor_id, None)
        PENDING_TOPIC_PICK[actor_id] = (team_id, chat_id, chat_title)
        note_pending("topic_pick", actor_id)
        try:
            await bot.send_message(
                actor_id,
                "Это группа с темами (форум): напиши (или перешли) любое сообщение прямо в ту тему, "
                "куда публиковать расписание, — я запомню её за 30 минут.",
            )
        except Exception as e:
            log.warning("не отправил запрос темы %s: %s", actor_id, e)
        return
    text = _complete_group_link(kind, team_id, chat_id, chat_title)
    clear_pending_for_user(actor_id)
    if text:
        try:
            await bot.send_message(actor_id, text)
        except Exception as e:
            log.warning("не отправил подтверждение привязки группы %s: %s", actor_id, e)


async def handle_group_start(message: Message, command: Optional[CommandObject]):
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


@group_router.my_chat_member()
async def on_bot_membership_changed(event):
    if event.chat.type == "channel":
        status = event.new_chat_member.status
        actor = event.from_user
        if status in ("administrator", "creator"):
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
                    f"Telegram-канал «{esc(event.chat.title or event.chat.id)}» сохранён для постов трансляций.",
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
    if not _pending_alive("group", actor.id):
        return
    kind, team_id = PENDING_GROUP_LINK[actor.id]
    if not can_manage(team_id, actor.id):
        clear_pending_for_user(actor.id)
        log.warning("сбросил привязку группы от пользователя %s без прав на команду %s", actor.id, team_id)
        return
    await _finish_group_pending(
        actor.id, kind, team_id, event.chat.id, event.chat.title,
        bool(getattr(event.chat, "is_forum", False)),
    )


@group_router.message(F.chat.type.in_({"group", "supergroup"}), F.new_chat_members)
async def on_group_join(message: Message):
    team = db.team_by_group(message.chat.id)
    if not team:
        return
    for u in message.new_chat_members:
        if u.is_bot:
            continue
        db.upsert_passive_person(team["id"], u.id, u.username, u.first_name)


@group_router.message(F.chat.type.in_({"group", "supergroup"}))
async def on_group_message(message: Message):
    if message.from_user:
        uid = message.from_user.id
        pending = PENDING_TOPIC_PICK.get(uid)
        if pending and _pending_alive("topic_pick", uid) and pending[1] == message.chat.id:
            team_id, chat_id, chat_title = pending
            if can_manage(team_id, uid):
                PENDING_TOPIC_PICK.pop(uid, None)
                PENDING_TOPIC_NAME[uid] = (team_id, chat_id, chat_title, message.message_thread_id)
                note_pending("topic_name", uid)
                try:
                    await bot.send_message(
                        uid,
                        "Эту тему запомнил. Пришли короткое название для настроек (например «Трансляция»).",
                    )
                except Exception as e:
                    log.warning("не отправил запрос названия темы %s: %s", uid, e)
            else:
                clear_pending_for_user(uid)

    team = db.team_by_group(message.chat.id)
    if not team or not message.from_user or message.from_user.is_bot:
        return
    db.upsert_passive_person(
        team["id"], message.from_user.id, message.from_user.username, message.from_user.first_name
    )


@router.errors()
@group_router.errors()
@fallback_router.errors()
async def on_error(event: ErrorEvent):
    """Ни один callback не должен остаться без ответа (вечный спиннер = ощущение игнора)."""
    exc = event.exception
    text = str(exc)
    cb = getattr(event.update, "callback_query", None) if event.update else None
    if isinstance(exc, TelegramBadRequest):
        if "query is too old" in text or "query ID is invalid" in text:
            log.info("клиентское нажатие устарело (бот уже обработал или очередь была занята)")
            return True
        if "message is not modified" in text:
            if cb is not None:
                try:
                    await cb.answer()
                except Exception:
                    pass
            return True
    if isinstance(exc, TelegramNetworkError):
        log.warning("сеть до Telegram моргнула при обработке апдейта: %s", exc)
        if cb is not None:
            try:
                await cb.answer("Сеть моргнула — нажми ещё раз, повторное нажатие безопасно")
            except Exception:
                pass
        return True
    log.exception("ошибка при обработке апдейта: %s", exc)
    if cb is not None:
        try:
            await cb.answer("Не получилось выполнить — попробуй ещё раз")
        except Exception:
            pass
    return True


@fallback_router.message(F.chat.type == "private")
async def fallback(message: Message):
    uid = message.from_user.id
    pending = PENDING_TOPIC_NAME.pop(uid, None)
    if pending and _pending_alive("topic_name", uid):
        team_id, chat_id, chat_title, thread_id = pending
        team = db.get_team(team_id)
        if team and can_manage(team_id, uid):
            label = (message.text or "").strip()[:64] or f"Тема {thread_id or 'общая'}"
            db.set_setting(team_id, "publish_chat", chat_id)
            db.set_setting(team_id, "publish_chat_title", chat_title or str(chat_id))
            db.set_setting(team_id, "publish_thread_id", thread_id or "")
            db.set_setting(team_id, "publish_thread_title", label)
            await message.answer(
                f"Готово: расписание «{esc(team['name'])}» буду публиковать в «{esc(label)}» ({esc(chat_title or chat_id)})."
            )
            return
    if await try_text_confirmation(message):
        return
    if has_console_access(uid):
        await show_teams_screen(message, uid)
        return
    await message.answer(
        "Я бот расписаний. Ответить на участие можно кнопками «Смогу» / «Не смогу» "
        "в моих сообщениях или кнопками под постом расписания в общем чате. "
        "Если хочешь отказаться от участия — напиши «Не смогу» или отправь ❌."
    )
