"""Алгоритм составления расписания и его текстовое оформление. Всё per-команда."""
import random
from datetime import date as date_cls, datetime
from typing import Optional

import db
from config import (
    HISTORY_DEPTH,
    LEARN_HALF_LIFE_DAYS,
    LEARN_INFLUENCE,
    LEARN_WEIGHTS,
    MONTHS_GEN,
)


def parse_date(text: str) -> Optional[str]:
    """Принимает 23.08.2026, 23.08, 2026-08-23 -> 'YYYY-MM-DD'."""
    text = text.strip()
    today = date_cls.today()
    for fmt, need_year in (("%Y-%m-%d", True), ("%d.%m.%Y", True), ("%d.%m", False)):
        try:
            d = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if not need_year:
            d = d.replace(year=today.year)
            if d < today:
                d = d.replace(year=today.year + 1)
        return d.isoformat()
    return None


def human_date(iso: str) -> str:
    d = date_cls.fromisoformat(iso)
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"


def learned_scores(team_id: int, role: str, iso_date: str) -> dict:
    """Чему бот научился на правках оператора: person_id -> предпочтение.

    Плюс — оператор сам ставил этого человека на эту роль, минус — снимал
    или человек отказывался. Старые сигналы затухают: привычка полугодовой
    давности не должна перевешивать вчерашнее решение.
    """
    target = date_cls.fromisoformat(iso_date)
    scores: dict = {}
    for sig in db.signals_for_role(team_id, role):
        weight = LEARN_WEIGHTS.get(sig["kind"], 0)
        if not weight:
            continue
        days = abs((target - date_cls.fromisoformat(sig["date"])).days)
        weight *= 0.5 ** (days / LEARN_HALF_LIFE_DAYS)
        # сигнал с того же дня недели говорит о человеке больше
        if sig["weekday"] == target.weekday():
            weight *= 1.5
        if sig["kind"] in ("manual_remove", "decline"):
            weight = -weight
        scores[sig["person_id"]] = scores.get(sig["person_id"], 0) + weight
    return scores


def rank_candidates(team_id: int, role: str, iso_date: str, exclude: set) -> list:
    """Кандидаты на служение, от самого подходящего к запасному.

    Подмена — крайняя мера: сначала перебираются все, для кого это служение
    основное, и только когда основных не осталось (заняты, отказались,
    выключены), в дело идут те, кто умеет подменить. Это жёсткое правило,
    его не перебивают ни нагрузка, ни выученные предпочтения.

    Внутри своей группы кандидаты сортируются по цене: равномерность
    (кто давно не служил) плюс то, чему бот научился на правках оператора.
    Ничьи разрешаются жребием, привязанным к дате, чтобы черновик
    был воспроизводим.
    """
    counts = db.load_counts(team_id, iso_date, HISTORY_DEPTH)
    last = db.served_last_time(team_id, iso_date)
    learned = learned_scores(team_id, role, iso_date)
    people = [p for p in db.people_for_role(team_id, role) if p["id"] not in exclude]
    rnd = random.Random(f"{iso_date}:{role}")

    def key(p):
        cost = (
            2.0 * (1 if p["id"] in last else 0)     # два раза подряд — нежелательно
            + counts.get(p["id"], 0)                # нагрузка за последние расписания
            - LEARN_INFLUENCE * learned.get(p["id"], 0)
            + rnd.random() * 0.01                   # мизерный шум против ничьих
        )
        # первый элемент — жёсткая граница: подмена всегда после основных
        return (0 if p["is_primary"] else 1, cost)

    return sorted(people, key=key)


def explain(team_id: int, role: str, iso_date: str, person_id: int) -> str:
    """Человеческое объяснение, почему кандидат стоит там, где стоит."""
    learned = learned_scores(team_id, role, iso_date).get(person_id, 0)
    if learned > 0.3:
        return "ты сам его сюда ставил"
    if learned < -0.3:
        return "ты его отсюда убирал или он отказывался"
    return ""


def build_draft(team_id: int, iso_date: str, keep_confirmed: bool = False) -> int:
    """Создать (или пересобрать) черновик расписания команды на дату. Возвращает schedule_id."""
    schedule_id = db.create_schedule(team_id, iso_date)

    kept: dict = {}
    if keep_confirmed:
        for a in db.assignments_of(schedule_id):
            if a["status"] == "confirmed" and a["person_id"]:
                kept[(a["role"], a["slot"])] = a["person_id"]

    busy = set(kept.values())
    declined_all = db.declined_people(schedule_id)

    for role in db.roles_for_team(team_id):
        for slot in range(role.slots):
            if (role.key, slot) in kept:
                continue
            exclude = busy | db.declined_people(schedule_id, role.key) | declined_all
            candidates = rank_candidates(team_id, role.key, iso_date, exclude)
            if candidates:
                person = candidates[0]
                busy.add(person["id"])
                db.put_assignment(schedule_id, role.key, slot, person["id"], "pending")
            else:
                db.put_assignment(schedule_id, role.key, slot, None, "vacant")

    db.set_schedule_status(schedule_id, "draft")
    return schedule_id


def find_replacement(schedule_id: int, role: str, iso_date: str) -> Optional[int]:
    """Кого позвать вместо отказавшегося: тот, кто точно умеет это служение."""
    sched = db.get_schedule_by_id(schedule_id)
    exclude = db.busy_people(schedule_id) | db.declined_people(schedule_id)
    candidates = rank_candidates(sched["team_id"], role, iso_date, exclude)
    return candidates[0]["id"] if candidates else None


def _mention(row) -> str:
    if row["username"]:
        return f"{row['name']} @{row['username']}"
    return row["name"]


def render(schedule_id: int, draft: bool = False) -> str:
    """Текст расписания в привычном формате."""
    sched = db.get_schedule_by_id(schedule_id)
    rows = db.assignments_of(schedule_id)
    by_role: dict = {}
    for r in rows:
        by_role.setdefault(r["role"], []).append(r)

    lines = [f"РАСПИСАНИЕ НА {human_date(sched['date'])}", ""]
    for role in db.roles_for_team(sched["team_id"]):
        items = sorted(by_role.get(role.key, []), key=lambda r: r["slot"])
        if not items:
            continue
        if role.slots == 1:
            a = items[0]
            who = _mention(a) if a["person_id"] else "— нужен человек —"
            mark = _status_mark(a, draft)
            lines.append(f"{role.emoji} {role.title} • {who}{mark}")
        else:
            lines.append(f"{role.emoji} {role.plural}: ")
            for a in items:
                who = _mention(a) if a["person_id"] else "— нужен человек —"
                mark = _status_mark(a, draft)
                lines.append(f"    • {who}{mark}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _status_mark(a, draft: bool) -> str:
    if not draft:
        return ""
    return {
        "confirmed": " ✅",
        "pending": " ⏳",
        "declined": " ❌",
        "vacant": " ⚠️",
    }.get(a["status"], "")


def promotion_hints(team_id: int) -> list:
    """Кого оператор упорно ставит на подмену — намёк перевести в основные."""
    hints = []
    for role in db.roles_for_team(team_id):
        counts: dict = {}
        names: dict = {}
        for sig in db.signals_for_role(team_id, role.key):
            if sig["kind"] != "manual_add":
                continue
            counts[sig["person_id"]] = counts.get(sig["person_id"], 0) + 1
            names[sig["person_id"]] = sig["name"]
        for pid, n in counts.items():
            if n < 2:
                continue
            skill = next(
                (s for s in db.skills_of(pid) if s["role"] == role.key), None
            )
            if skill and not skill["is_primary"]:
                hints.append((role, names[pid], n))
    return hints


def learned_summary(team_id: int) -> list:
    """Сводка выученного для показа оператору: [(роль, [(имя, знак, сила, раз)])]."""
    today = date_cls.today().isoformat()
    out = []
    for role in db.roles_for_team(team_id):
        scores = learned_scores(team_id, role.key, today)
        counts: dict = {}
        names: dict = {}
        for sig in db.signals_for_role(team_id, role.key):
            if sig["kind"] in ("manual_add", "manual_remove"):
                counts[sig["person_id"]] = counts.get(sig["person_id"], 0) + 1
            names[sig["person_id"]] = sig["name"]
        rows = [
            (names.get(pid, "?"), score, counts.get(pid, 0))
            for pid, score in scores.items()
            if abs(score) >= 0.3
        ]
        if rows:
            out.append((role, sorted(rows, key=lambda r: -r[1])))
    return out
