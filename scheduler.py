"""Алгоритм составления расписания и его текстовое оформление. Всё per-команда."""
import random
from datetime import date as date_cls, datetime
from typing import Optional

import db
from config import (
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


def rank_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set = frozenset()
) -> list:
    """Кандидаты на служение, от самого подходящего к запасному.

    Подмена — крайняя мера: сначала перебираются все, для кого это служение
    основное, и только когда основных не осталось (заняты, отказались,
    выключены), в дело идут те, кто умеет подменить. Это жёсткое правило,
    его не перебивают ни нагрузка, ни выученные предпочтения.

    Обычная роль ищет среди СВОБОДНЫХ (не входящих в `busy`) — стандартная
    логика «не занять человека дважды в один день». Роль с флагом
    `pick_from_serving` (например «уборка») работает наоборот: кандидаты —
    только те, кто и так уже в `busy` (занят другим служением в этот день),
    остальные не имеет смысла звать. `declined` исключается в любом случае.

    Внутри своей группы кандидаты сортируются по цене: баллы за календарный
    месяц (кто меньше служил в этом месяце — вперёд) плюс то, чему бот
    научился на правках оператора. Мягкий приоритет: человек с большим
    счётом всё равно остаётся кандидатом и выйдет, если других нет.
    Ничьи разрешаются жребием, привязанным к дате, чтобы черновик
    был воспроизводим.
    """
    role_obj = db.role_by_key(team_id, role)
    from_serving = bool(role_obj and role_obj.pick_from_serving)
    counts = db.month_points(team_id, iso_date)
    last = db.served_last_time(team_id, iso_date)
    learned = learned_scores(team_id, role, iso_date)
    pool = db.people_for_role(team_id, role)
    if from_serving:
        people = [p for p in pool if p["id"] in busy and p["id"] not in declined]
    else:
        people = [p for p in pool if p["id"] not in busy and p["id"] not in declined]
    rnd = random.Random(f"{iso_date}:{role}")

    def key(p):
        cost = (
            2.0 * (1 if p["id"] in last else 0)     # два раза подряд — нежелательно
            + counts.get(p["id"], 0)                # баллы за этот месяц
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
    kept_text: dict = {}
    assignments = db.assignments_of(schedule_id)
    role_map = {r.key: r for r in db.roles_for_team(team_id)}
    # Бронь дополнительной роли требует сохранить и основное назначение.
    serving_required = {a["person_id"] for a in assignments
                        if a["reserved"] and a["role"] in role_map
                        and role_map[a["role"]].pick_from_serving}
    for a in assignments:
        role = role_map.get(a["role"])
        if not role or not 0 <= a["slot"] < role.slots:
            continue
        keep_serving = (a["person_id"] in serving_required and not role.pick_from_serving
                        and not role.text_input and a["status"] in {"pending", "confirmed"})
        if a["person_id"] and (a["reserved"] or keep_serving or (keep_confirmed and a["status"] == "confirmed")):
            kept[(a["role"], a["slot"])] = a["person_id"]
        elif keep_confirmed and a["status"] == "confirmed" and a["text_value"]:
            kept_text[(a["role"], a["slot"])] = a["text_value"]

    busy = set(kept.values())
    declined_all = db.declined_people(schedule_id)

    # роли pick_from_serving («уборка» и т.п.) заполняем последними — иначе
    # кандидатов набирать не из кого: busy ещё пуст, пока не разобраны
    # обычные роли. text_input-роли («группа прославления» и т.п.) в подборе
    # кандидатов не участвуют вообще — их вписывает куратор вручную.
    all_roles = db.roles_for_team(team_id)
    text_roles = [r for r in all_roles if r.text_input]
    roles = [r for r in all_roles if not r.pick_from_serving and not r.text_input]
    roles += [r for r in all_roles if r.pick_from_serving and not r.text_input]

    for role in text_roles:
        for slot in range(role.slots):
            text_value = kept_text.get((role.key, slot))
            if text_value:
                db.put_assignment(schedule_id, role.key, slot, None, "confirmed", text_value)
            else:
                db.put_assignment(schedule_id, role.key, slot, None, "vacant")

    for role in roles:
        # для обычной роли занятость (busy) сама исключает повтор в её же
        # слотах; для pick_from_serving busy — это критерий ВКЛЮЧЕНИЯ, так что
        # без отдельного счётчика один и тот же человек мог бы занять сразу
        # оба слота «уборки» — он ведь как был, так и остаётся «занят»
        used_this_role = {kept[(role.key, s)] for s in range(role.slots) if (role.key, s) in kept}
        for slot in range(role.slots):
            if (role.key, slot) in kept:
                continue
            declined = db.declined_people(schedule_id, role.key) | declined_all | used_this_role
            candidates = rank_candidates(team_id, role.key, iso_date, busy, declined)
            if candidates:
                person = candidates[0]
                busy.add(person["id"])
                used_this_role.add(person["id"])
                db.put_assignment(schedule_id, role.key, slot, person["id"], "pending")
            else:
                db.put_assignment(schedule_id, role.key, slot, None, "vacant")

    db.set_schedule_status(schedule_id, "draft")
    return schedule_id


def open_slots(schedule_id: int, role: str) -> list[int]:
    """Свободные слоты роли: не подтверждённые и не забронированные."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    role_obj = db.role_by_key(sched["team_id"], role)
    if not role_obj:
        return []
    rows = {a["slot"]: a for a in db.assignments_of(schedule_id) if a["role"] == role}
    return [
        slot for slot in range(role_obj.slots)
        if slot not in rows
        or (rows[slot]["status"] != "confirmed" and not rows[slot]["reserved"])
    ]


def broadcast_candidates(team_id: int, role: str, iso_date: str) -> list:
    """Все, кто в теории может послужить эту роль в этот день.

    Черновые (ещё не подтверждённые) назначения занятостью не считаются:
    спрашиваем сразу всех подходящих, слот достанется первому ответившему.
    """
    sched = db.get_schedule(team_id, iso_date)
    role_obj = db.role_by_key(team_id, role)
    if not sched or not role_obj or role_obj.text_input:
        return []
    if role_obj.pick_from_serving:
        busy = db.busy_people(sched["id"])
    else:
        normal = {
            r.key for r in db.roles_for_team(team_id)
            if not r.pick_from_serving and not r.text_input
        }
        busy = {
            a["person_id"] for a in db.assignments_of(sched["id"])
            if a["person_id"] and a["role"] in normal
            and (a["status"] == "confirmed" or a["reserved"])
        }
    confirmed_here = {
        a["person_id"] for a in db.assignments_of(sched["id"])
        if a["role"] == role and a["person_id"] and a["status"] == "confirmed"
    }
    reserved_here = {
        a["person_id"] for a in db.assignments_of(sched["id"])
        if a["role"] == role and a["person_id"] and a["reserved"]
    }
    declined = db.declined_people(sched["id"]) | confirmed_here | reserved_here
    return rank_candidates(team_id, role, iso_date, busy, declined)


def _mention(row) -> str:
    if row["username"]:
        return f"{row['name']} @{row['username']}"
    return row["name"]


def _who(a, role) -> str:
    if role.text_input:
        return a["text_value"] or "— не указано —"
    return _mention(a) if a["person_id"] else "— нужен человек —"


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
            who = _who(a, role)
            mark = _status_mark(a, draft)
            lines.append(f"{role.emoji} {role.title} • {who}{mark}")
        else:
            lines.append(f"{role.emoji} {role.plural}: ")
            for a in items:
                who = _who(a, role)
                mark = _status_mark(a, draft)
                lines.append(f"    • {who}{mark}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _status_mark(a, draft: bool) -> str:
    if not draft:
        return ""
    return (" 🔒" if a["reserved"] else "") + {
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
