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
    """Сколько часов до начала события по локальному времени бота."""
    return (_service_start_dt(team_id, iso) - local_now()).total_seconds() / 3600


def _days_until(iso: str, today: date_cls) -> int:
    return (date_cls.fromisoformat(iso) - today).days


def _role_layout_changed(schedule_id: int, team_id: int) -> bool:
    expected = {
        (role.key, "responsible", slot)
        for role in db.roles_for_team(team_id) for slot in range(role.slots)
    }
    actual = {
        (a["role"], a["kind"], a["slot"])
        for a in db.assignments_of(schedule_id) if a["kind"] == "responsible"
    }
    return bool(expected - actual)


async def create_due_schedules(team_id: int) -> list:
    """В один срок собрать, спросить и опубликовать ближайшее расписание команды."""
    today = local_now().date()
    iso = scheduler.nearest_service_date(team_id, today)
    if _days_until(iso, today) < 0 or _days_until(iso, today) > max(0, db.get_int(team_id, "lead_days")):
        return []
    if scheduler.service_started(team_id, iso) or not db.roles_for_team(team_id):
        return []

    existing = db.get_schedule(team_id, iso)
    was_published = bool(existing and existing["status"] == "published")
    if existing is None or not was_published or _role_layout_changed(existing["id"], team_id):
        schedule_id = scheduler.build_draft(team_id, iso, keep_confirmed=True)
    else:
        schedule_id = existing["id"]
    await ask_everyone(schedule_id)
    if was_published:
        await sync_published_schedule(schedule_id)
        return []

    if await publish_schedule(schedule_id):
        db.set_app_setting(f"auto_pub_err:{schedule_id}", "")
        if not db.get_setting(team_id, "publish_chat") and sending_allowed():
            marker = f"auto_chat_notice:{schedule_id}"
            if not db.get_app_setting(marker):
                await notify_team(
                    team_id,
                    f"Расписание на {scheduler.human_date(iso)} готово. Укажи чат в настройках — опубликую его туда.",
                    markup=kb.open_schedule(team_id, iso),
                )
                db.set_app_setting(marker, "1")
        return [iso]
    return []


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
    if stats.get("not_served"):
        lines += ["", "<b>Не служили:</b>"]
        for row in stats["not_served"][:8]:
            lines.append(f"• {esc(row['name'])} — {row['n']}")
        if len(stats["not_served"]) > 8:
            lines.append(f"… и ещё {len(stats['not_served']) - 8}")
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
