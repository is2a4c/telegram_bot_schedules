"""Автопилот всегда включён: ведёт только ближайшее служение каждой команды.

Будущие даты и брони на будущее не пересобираются и не опрашиваются, пока их дата
не станет ближайшей. Уже начавшееся служение автопилот заново не публикует.
"""
import logging
from datetime import date as date_cls, datetime, time, timedelta

import keyboards as kb
import db
import scheduler
from access import esc
from assignments import ask_everyone, publish_schedule, review_attendance, sync_published_schedule
from config import MONTHS_NOM
from notifications import local_now, sending_allowed
from notifier import notify_team

log = logging.getLogger("media_bot.auto")


def _service_start_dt(team_id: int, iso: str) -> datetime:
    day = date_cls.fromisoformat(iso)
    start_time = db.service_start_for(team_id, iso)
    if start_time:
        hours, minutes = (int(x) for x in start_time.split(":"))
        return datetime.combine(day, time(hours, minutes))
    return datetime.combine(day, datetime.min.time())


def _hours_left(team_id: int, iso: str) -> float:
    """Сколько часов до начала служения по локальному времени бота."""
    start = _service_start_dt(team_id, iso)
    return (start - local_now()).total_seconds() / 3600


def _days_until(iso: str, today: date_cls) -> int:
    return (date_cls.fromisoformat(iso) - today).days


async def create_due_schedules(team_id: int) -> list:
    """В один срок собрать, спросить и опубликовать основное служение и уборку."""
    today = local_now().date()
    iso = scheduler.nearest_service_date(team_id, today)
    if _days_until(iso, today) < 0 or _days_until(iso, today) > max(0, db.get_int(team_id, "lead_days")):
        return []
    if scheduler.service_started(team_id, iso):
        return []

    published = []
    for kind in ("main", "cleaning"):
        existing = db.get_schedule(team_id, iso, kind)
        if existing and existing["status"] == "published":
            await sync_published_schedule(existing["id"])
            continue
        schedule_id = scheduler.build_draft(team_id, iso, keep_confirmed=True, kind=kind)
        await ask_everyone(schedule_id)
        if await publish_schedule(schedule_id):
            published.append(kind)
        if not db.get_setting(team_id, "publish_chat") and sending_allowed():
            marker = f"auto_chat_notice:{schedule_id}"
            if not db.get_app_setting(marker):
                await notify_team(
                    team_id,
                    f"Расписание на {scheduler.human_date(iso)} готово. Укажи чат в настройках — опубликую его туда.",
                    markup=kb.open_schedule(team_id, iso),
                )
                db.set_app_setting(marker, "1")
    return [iso] if published else []


async def publish_due(team_id: int) -> list:
    """Совместимость со старыми вызовами: отдельного таймера публикации больше нет."""
    return await create_due_schedules(team_id)


def _previous_month(today) -> tuple[str, str, str, int]:
    last = today.replace(day=1) - timedelta(days=1)
    first = last.replace(day=1)
    return first.isoformat(), last.isoformat(), f"{last.year}-{last.month:02d}", last.month


def _report_text(stats: dict, month: int, team_name: str) -> str:
    lines = [
        f"📊 <b>{esc(team_name)}</b> — итоги за {MONTHS_NOM[month - 1]}",
        f"Событий: {stats['schedules']} · незакрытых мест: {stats['vacant']}",
    ]
    if stats["served"]:
        lines += ["", "<b>Участвовали в основных ролях:</b>"]
        for row in stats["served"][:15]:
            lines.append(f"• {esc(row['name'])} — {row['n']}")
        if len(stats["served"]) > 15:
            lines.append(f"… и ещё {len(stats['served']) - 15}")
    else:
        lines += ["", "Подтверждённых участий за месяц нет."]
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
        lines += ["", f"Не участвовали: {len(stats['unserved'])} — {names}{tail}"]
    if stats["served"]:
        counts = [row["n"] for row in stats["served"]]
        lines.append(f"\nРазброс нагрузки: {min(counts)}–{max(counts)} событий.")
    return "\n".join(lines)


async def monthly_reports(today=None) -> list:
    """1-го числа (и до 3-го в окне отправок) — итоги прошлого месяца кураторам и суперадминам."""
    today = today or local_now().date()
    if not sending_allowed():
        return []
    if today.day > 3:
        return []
    first, last, period, month = _previous_month(today)
    sent = []
    for team in db.all_teams():
        try:
            key = f"monthly_report:{team['id']}"
            if db.get_app_setting(key) == period:
                continue
            stats = db.monthly_stats(team["id"], first, last)
            delivered = 1
            if stats["schedules"]:
                delivered = await notify_team(team["id"], _report_text(stats, month, team["name"]))
            if delivered is None or delivered != 0:
                db.set_app_setting(key, period)
                sent.append(team["id"])
        except Exception:
            log.exception("не смог отправить месячный отчёт команды %s", team["id"])
    return sent


async def tick():
    """Один проход автопилота; личные отправки сами ждут дневного окна."""
    try:
        await monthly_reports()
    except Exception:
        log.exception("сбой месячных отчётов")
    for team in db.all_teams():
        try:
            tomorrow = (local_now().date() + timedelta(days=1)).isoformat()
            for sched in db.recent_schedules(team["id"], 50, tomorrow):
                if sched["status"] == "published" and scheduler.service_started(team["id"], sched["date"]):
                    await review_attendance(sched["id"])
            await create_due_schedules(team["id"])
        except Exception:
            log.exception("сбой автопилота команды %s (%s)", team["id"], team["name"])
