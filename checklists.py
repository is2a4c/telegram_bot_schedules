"""Доменная логика, представления и фоновые задачи чек-листов."""
import asyncio
import logging
import re
from datetime import date as date_cls, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import keyboards as kb
import db
import scheduler
from aiogram.types import CallbackQuery
from access import can_edit_checklist, can_manage, can_mark_on_date, esc, role_scope
from app import bot
from config import (
    CHECKLIST_ESCALATE_MINUTES, CHECKLIST_REMIND_MINUTES,
    CHECKLIST_REPORT_DELAY_MINUTES, NOTIFICATION_END_HOUR,
    NOTIFICATION_START_HOUR, NOTIFICATION_TIMEZONE,
)
from notifications import local_now, sending_allowed
from notifier import notify_team

log = logging.getLogger("media_bot")

_checklist_lock = asyncio.Lock()


_checklist_attempts = {}


_checklist_control_attempts = {}


MAX_CHECKLIST_ATTEMPTS = 3


CHECKLIST_GRACE_SECONDS = 10 * 60


CHECKLIST_PAGE_SIZE = 25


CHECKLIST_ITEM_PAGE_SIZE = 15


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
    now_minutes = now.hour * 60 + now.minute
    sent = 0
    for group in _group_checklist_rows(rows):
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
            now_naive = local_now()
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
        text = (
            f"⚠️ Чек-лист <b>{esc(row['title'])}</b> на "
            f"{scheduler.human_date(row['date'])} не закрыт: "
            f"{_checklist_problem(row)}.\nОтвечают: {names}."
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


def _group_checklist_rows(rows: list) -> list[list]:
    groups: dict = {}
    for row in rows:
        groups.setdefault((row["checklist_id"], row["schedule_id"]), []).append(row)
    return list(groups.values())


def _checklist_problem(row) -> str:
    unmarked = row["total"] - row["marked"]
    parts = []
    if unmarked:
        parts.append(f"не отмечено {unmarked} из {row['total']}")
    if row["issues"]:
        parts.append(f"проблем: {row['issues']}")
    return ", ".join(parts)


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
    now_minutes = now.hour * 60 + now.minute
    sent = 0
    for group in _group_checklist_rows(rows):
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
        names = ", ".join(esc(n) for n in sorted({item["name"] for item in group}))
        delivered = await notify_team(
            row["team_id"],
            f"📊 Итог чек-листа <b>{esc(row['title'])}</b> на "
            f"{scheduler.human_date(row['date'])}: {_checklist_problem(row)}.\n"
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
