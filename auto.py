"""Автопилот: сам собирает расписание к нужному дню, рассылает вопросы и публикует.

Крутится по всем командам разом — у каждой свои настройки/дни/куратор.
"""
import logging
from datetime import date as date_cls, datetime, time, timedelta

import db
import scheduler
from notifications import sending_allowed

log = logging.getLogger("media_bot.auto")


def _hours_left(team_id: int, iso: str) -> float:
    """Сколько часов до начала служения: учитываем время начала для этого дня."""
    day = date_cls.fromisoformat(iso)
    start_time = db.service_start_for(team_id, iso)
    if start_time:
        hours, minutes = (int(x) for x in start_time.split(":"))
        start = datetime.combine(day, time(hours, minutes))
    else:
        start = datetime.combine(day, datetime.min.time())
    return (start - datetime.now()).total_seconds() / 3600


async def create_due_schedules(team_id: int) -> list:
    """Собрать расписания команды на ближайшие служения и разослать вопросы."""
    from bot import ask_everyone, notify_team, esc

    lead = db.get_int(team_id, "lead_days")
    days = db.service_days(team_id)
    today = date_cls.today()
    created = []

    for shift in range(0, lead + 1):
        d = today + timedelta(days=shift)
        if d.weekday() not in days:
            continue
        iso = d.isoformat()
        existing = db.get_schedule(team_id, iso)
        if existing and existing["status"] not in {"draft", "reserved"}:
            continue          # уже опрашиваем или опубликовано — не вмешиваемся
        # черновик мог быть собран заранее руками: тогда просто рассылаем вопросы
        schedule_id = (existing["id"] if existing and existing["status"] != "reserved"
                       else scheduler.build_draft(team_id, iso, keep_confirmed=True))
        asked = await ask_everyone(schedule_id)
        db.set_schedule_status(schedule_id, "polling")
        created.append(iso)
        what = "Собрал расписание" if not existing else "Разослал вопросы по расписанию"
        gaps = [a for a in db.assignments_of(schedule_id) if a["status"] == "vacant"]
        tail = f"\n⚠️ Незакрытых служений: {len(gaps)}" if gaps else ""
        await notify_team(
            team_id,
            f"🤖 {what} на {scheduler.human_date(iso)} — "
            f"спросил {asked} чел.{tail}\n\n"
            f"<pre>{esc(scheduler.render(schedule_id, draft=True))}</pre>",
        )
    return created


async def publish_due(team_id: int) -> list:
    """Опубликовать то, что вот-вот начнётся (или попросить куратора нажать кнопку)."""
    from bot import bot, notify_team, esc, publish_kwargs
    import keyboards as kb

    hours = db.get_int(team_id, "publish_hours")
    auto_publish = db.get_flag(team_id, "auto_publish")
    chat = db.get_setting(team_id, "publish_chat")
    done = []

    for s in db.schedules_from(team_id, date_cls.today().isoformat()):
        if s["status"] in {"published", "reserved"}:
            continue
        if _hours_left(team_id, s["date"]) > hours:
            continue
        text = scheduler.render(s["id"], draft=False)
        if auto_publish and chat:
            try:
                await bot.send_message(chat, text, parse_mode=None, **publish_kwargs(team_id))
            except Exception as e:
                # не долбим куратора каждые полчаса: помечаем и просим нажать кнопку
                log.warning("не смог опубликовать: %s", e)
                if s["status"] != "ready":
                    db.set_schedule_status(s["id"], "ready")
                    await notify_team(
                        team_id,
                        f"⚠️ Не смог отправить расписание на "
                        f"{scheduler.human_date(s['date'])} в чат: {e}",
                        markup=kb.publish_prompt(team_id, s["date"]),
                    )
                continue
            db.set_schedule_status(s["id"], "published")
            done.append(s["date"])
            await notify_team(team_id, f"🤖 Опубликовал расписание на {scheduler.human_date(s['date'])}.")
        elif s["status"] != "ready":
            db.set_schedule_status(s["id"], "ready")
            done.append(s["date"])
            silent = [
                esc(a["name"]) for a in db.assignments_of(s["id"]) if a["status"] == "pending"
            ]
            tail = "\n\nЕщё не ответили: " + ", ".join(silent) if silent else ""
            await notify_team(
                team_id,
                f"🤖 Расписание на {scheduler.human_date(s['date'])} готово.{tail}"
                f"\n\n<pre>{esc(text)}</pre>",
            )
            await notify_team(team_id, "Публикуем?", markup=kb.publish_prompt(team_id, s["date"]))
    return done


async def tick():
    """Один проход автопилота по всем командам."""
    if not sending_allowed():
        return
    for team in db.all_teams():
        if not db.get_flag(team["id"], "auto_enabled"):
            continue
        try:
            await create_due_schedules(team["id"])
            await publish_due(team["id"])
        except Exception:
            log.exception("сбой автопилота команды %s (%s)", team["id"], team["name"])
