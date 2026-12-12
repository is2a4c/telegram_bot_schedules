"""Общие команды, обучение, привязка групп, обработка ошибок и fallback."""
import asyncio
import logging
from datetime import date as date_cls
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
    is_superadmin, require_team, show_teams_screen,
)
from app import bot
from checklists import person_checklist_buttons
from config import ASSIGNMENT_SILENCE_HOURS, LEARN_HALF_LIFE_DAYS
from notifications import local_now

log = logging.getLogger("media_bot")
router = Router()
group_router = Router()
fallback_router = Router()

HOWTO = (
    "<b>Как это работает</b>\n\n"
    "1. <b>Команда</b> — отметь, кто может быть ответственным, а кто проходит обучение "
    "в роли стажёра.\n"
    "2. <b>Автопилот</b> — выбери дни служений и за сколько дней собирать расписание.\n"
    "3. Я сам назначаю ответственных — в первую очередь тех, кто дольше не служил, "
    "затем добавляю стажёров. "
    "Вопрос получает только назначенный человек. При отказе предлагаю место следующему.\n"
    f"4. Через {ASSIGNMENT_SILENCE_HOURS:g} ч. молчания напоминаю человеку и даю куратору "
    "список других кандидатов. За сутки до служения закрываю оставшиеся роли и публикую "
    "расписание, затем уведомляю участников и всех, кого касаются изменения.\n"
    "5. Учусь на твоих правках: если меняешь мой выбор кнопкой «✏️ Заменить», "
    "запоминаю, кого ты ставишь на это служение, и дальше ставлю его сам. "
    "Что выучил — видно в «🧠 Чему я научился», там же можно всё сбросить.\n\n"
    "Если замену найти не из кого — напишу тебе, решать будешь ты.\n\n"
    "Люди должны один раз нажать «Старт» у этого бота — иначе Telegram "
    "не даст мне им написать."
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
            f"Твои служения: {names or 'пока не назначены'}.\n"
            f"{personal_priority_text(row['team_id'], row['id'])}\n\n"
            "Когда будет расписание — напишу и спрошу, сможешь ли ты.",
            reply_markup=kb.person_checklists(with_checklists) if with_checklists else None,
        )
    else:
        await message.answer(
            "Привет! Я бот расписаний медиа-служения.\n"
            "Тебя пока нет в списке — попроси куратора добавить."
        )


@router.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    if not has_console_access(cb.from_user.id):
        return
    await state.set_state(None)  # цель отмены TeamForm — не оставлять висящее ожидание текста
    await show_teams_screen(cb, cb.from_user.id)
    await cb.answer()


@router.callback_query(F.data == "pub")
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


@router.callback_query(F.data == "howto")
async def cb_howto(cb: CallbackQuery):
    if not has_console_access(cb.from_user.id):
        return
    await cb.message.edit_text(
        HOWTO,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[kb.back()]]),
    )
    await cb.answer()


@router.callback_query(F.data == "learn")
async def cb_learn(cb: CallbackQuery, state: FSMContext):
    team_id = await require_team(cb, state)
    if team_id is None:
        return
    await cb.message.edit_text(learned_text(team_id), reply_markup=kb.learned_menu(team_id))
    await cb.answer()


@router.callback_query(F.data.startswith("learn:forget"))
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
        lines.append("\n<b>Может, перевести в ответственные?</b>")
        for role, name, times in hints:
            lines.append(
                f"   {role.emoji} {esc(name)} — ставил его на «{role.title}» {times} раз, "
                "но там он пока стажёр и самостоятельно не назначается."
            )
    lines.append(
        "\n<i>Свежие правки весят больше старых: через "
        f"{int(LEARN_HALF_LIFE_DAYS)} дней вес падает вдвое.</i>"
    )
    return "\n".join(lines)


@router.message(Command("help"))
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


async def ensure_bot_username() -> Optional[str]:
    """BOT_USERNAME обычно заполняется при старте (main()) или в heartbeat_loop,
    но если сеть в тот момент подглючила, к моменту показа кнопки его может ещё
    не быть — тогда ссылка получилась бы битой (t.me/?startgroup=...) и Telegram
    просто ответит общей ошибкой на клике. Короткая (5 с) попытка здесь дешевле,
    чем ловить это потом по жалобе «кнопка не работает»."""
    if app.BOT_USERNAME:
        return app.BOT_USERNAME
    try:
        me = await asyncio.wait_for(bot.get_me(), timeout=5)
        app.BOT_USERNAME = me.username
    except Exception as e:
        log.warning("не смог получить username бота для диплинка: %s", e)
    return app.BOT_USERNAME or None


def group_link_url(kind: str, team_id: int, username: str) -> str:
    """Диплинк ?startgroup=... — тап открывает выбор чата и сам добавляет бота в него.

    Telegram присылает боту в этот чат «/start <payload>» сразу после добавления —
    это ловит cmd_start/handle_group_start. Но если бот в этой группе уже состоял
    (с прошлой попытки), повторное «добавление» через диплинк ничего не шлёт —
    поэтому есть и второй, независимый путь: PENDING_GROUP_LINK + my_chat_member
    ниже, который срабатывает на любое изменение статуса бота в группе, включая
    просто повышение до администратора."""
    return f"https://t.me/{username}?startgroup={kind}_{team_id}"


PENDING_GROUP_LINK: dict = {}


PENDING_TOPIC_PICK: dict = {}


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


@group_router.my_chat_member()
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


@router.errors()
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


@fallback_router.message(F.chat.type == "private")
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
