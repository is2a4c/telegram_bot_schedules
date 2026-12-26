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
from assignments import ask_everyone, publish_schedule, sync_published_schedule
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
    """Собрать и опросить ТОЛЬКО ближайшее служение в окне lead_days."""
    today = local_now().date()
    iso = scheduler.nearest_service_date(team_id, today)
    existing = db.get_schedule(team_id, iso)

    if existing and existing["status"] == "published":
        await sync_published_schedule(existing["id"])
        return []

    if _days_until(iso, today) < 0:
        return []
    lead = max(0, db.get_int(team_id, "lead_days"))
    if _days_until(iso, today) > lead:
        return []
    # Служение сегодня и уже началось — новый опрос не рассылаем
    if _hours_left(team_id, iso) < -1:
        return []

    schedule_id = scheduler.build_draft(team_id, iso, keep_confirmed=True)
    sched = db.get_schedule_by_id(schedule_id)
    if sched["status"] != "polling":
        db.set_schedule_status(schedule_id, "draft")
    asked = await ask_everyone(schedule_id)

    marker = f"auto_collect_notice:{schedule_id}"
    if not db.get_app_setting(marker):
        gaps = [
            a for a in db.assignments_of(schedule_id)
            if a["kind"] == "responsible" and a["status"] == "vacant"
        ]
        tail = f"\n⚠️ Незакрытых ролей: {len(gaps)}" if gaps else ""
        await notify_team(
            team_id,
            f"🤖 Собрал расписание на {scheduler.human_date(iso)} — "
            f"отправил вопросов {asked} чел.{tail}\n\n"
            f"<pre>{esc(scheduler.render(schedule_id, draft=True))}</pre>",
            markup=kb.open_schedule(team_id, iso),
        )
        db.set_app_setting(marker, "1")
    return [iso]


async def publish_due(team_id: int) -> list:
    """Автоматически опубликовать ближайшее служение в окно publish_hours (всегда вкл)."""
    hours = db.get_int(team_id, "publish_hours")
    today = local_now().date().isoformat()
    target = scheduler.nearest_service_date(team_id, local_now().date())
    done = []

    for s in db.schedules_from(team_id, today):
        if s["date"] != target or s["status"] in {"published", "reserved"}:
            continue
        left = _hours_left(team_id, s["date"])
        if left > hours or left < 0:
            continue
        try:
            ok = await publish_schedule(s["id"])
        except Exception as e:
            log.warning("не смог опубликовать: %s", e)
            ok = False
            error_text = str(e)
        else:
            error_text = "не закрыты роли" if not ok else ""
        if ok:
            db.set_app_setting(f"auto_pub_err:{s['id']}", "")
            done.append(s["date"])
            await notify_team(team_id, f"🤖 Опубликовал расписание на {scheduler.human_date(s['date'])}.")
        elif error_text != "не закрыты роли":
            # При незакрытых ролях publish_schedule уже один раз уведомил куратора сам.
            err_key = f"auto_pub_err:{s['id']}"
            signature = f"{s['date']}:{error_text[:120]}"
            if db.get_app_setting(err_key) != signature:
                db.set_app_setting(err_key, signature)
                await notify_team(
                    team_id,
                    f"⚠️ Не удалось отправить расписание на {scheduler.human_date(s['date'])} в чат ({error_text}). "
                    "Проверь настройки чата и права бота.",
                    markup=kb.open_schedule(team_id, s["date"]),
                )
    return done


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
    """Один проход автопилота по всем командам — автопилот всегда включён."""
    if not sending_allowed():
        return
    try:
        await monthly_reports()
    except Exception:
        log.exception("сбой месячных отчётов")
    for team in db.all_teams():
        try:
            await create_due_schedules(team["id"])
            await publish_due(team["id"])
        except Exception:
            log.exception("сбой автопилота команды %s (%s)", team["id"], team["name"])
