"""Автопилот: сам собирает расписание к нужному дню, рассылает вопросы и публикует.

Крутится по всем командам разом — у каждой свои настройки/дни/куратор.
"""
import logging
from datetime import date as date_cls, datetime, time, timedelta
from zoneinfo import ZoneInfo

import db
import scheduler
from config import MONTHS_NOM, NOTIFICATION_TIMEZONE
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


def _previous_month(today) -> tuple[str, str, str, int]:
    """(первое число, последнее число, 'YYYY-MM', номер месяца) прошлого месяца."""
    last = today.replace(day=1) - timedelta(days=1)
    first = last.replace(day=1)
    return first.isoformat(), last.isoformat(), f"{last.year}-{last.month:02d}", last.month


def _report_text(stats: dict, month: int, team_name: str) -> str:
    from bot import esc

    lines = [
        f"📊 <b>{esc(team_name)}</b> — итоги за {MONTHS_NOM[month - 1]}",
        f"Служений: {stats['schedules']} · вакансий: {stats['vacant']}",
    ]
    if stats["served"]:
        lines += ["", "<b>Служили:</b>"]
        for row in stats["served"][:15]:
            lines.append(f"• {esc(row['name'])} — {row['n']}")
        if len(stats["served"]) > 15:
            lines.append(f"… и ещё {len(stats['served']) - 15}")
    else:
        lines += ["", "Подтверждённых служений за месяц нет."]
    if stats["declined"]:
        lines += ["", "<b>Отказы:</b>"]
        for row in stats["declined"][:8]:
            lines.append(f"• {esc(row['name'])} — {row['n']}")
        if len(stats["declined"]) > 8:
            lines.append(f"… и ещё {len(stats['declined']) - 8}")
    if stats["unserved"]:
        names = ", ".join(esc(n) for n in stats["unserved"][:10])
        tail = (f" и ещё {len(stats['unserved']) - 10}"
                if len(stats["unserved"]) > 10 else "")
        lines += ["", f"Без служений: {len(stats['unserved'])} — {names}{tail}"]
    if stats.get("checklist_sent"):
        lines += [
            "",
            f"<b>Чек-листы:</b> отправлено {stats['checklist_sent']}, "
            f"закрыто {stats['checklist_closed']}, "
            f"с проблемами {stats['checklist_issues']}.",
        ]
    if stats["served"]:
        counts = [row["n"] for row in stats["served"]]
        lines.append(f"\nРазброс нагрузки: {min(counts)}–{max(counts)} служений.")
    return "\n".join(lines)


async def monthly_reports(today=None) -> list:
    """1-го числа — итоги прошлого месяца кураторам и суперадминам."""
    from bot import notify_team

    today = today or datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE)).date()
    if today.day > 3:
        return []
    first, last, period, month = _previous_month(today)
    sent = []
    for team in db.all_teams():
        key = f"monthly_report:{team['id']}"
        if db.get_app_setting(key) == period:
            continue
        stats = db.monthly_stats(team["id"], first, last)
        if stats["schedules"]:
            await notify_team(team["id"], _report_text(stats, month, team["name"]))
        db.set_app_setting(key, period)
        sent.append(team["id"])
    return sent


async def tick():
    """Один проход автопилота по всем командам."""
    if not sending_allowed():
        return
    await monthly_reports()
    for team in db.all_teams():
        if not db.get_flag(team["id"], "auto_enabled"):
            continue
        try:
            await create_due_schedules(team["id"])
            await publish_due(team["id"])
        except Exception:
            log.exception("сбой автопилота команды %s (%s)", team["id"], team["name"])
