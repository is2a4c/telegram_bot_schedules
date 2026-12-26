"""Алгоритм составления расписания, приоритеты, уборка и текстовые представления."""
import heapq
import math
import random
from datetime import date as date_cls, datetime, timedelta
from typing import Optional

import db
from config import (
    LEARN_HALF_LIFE_DAYS,
    LEARN_INFLUENCE,
    LEARN_WEIGHTS,
    MONTHS_GEN,
)
from notifications import local_now

CLEAN_KEY = db.CLEAN_ROLE_KEY
_WEEKDAY_NAMES = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]


def parse_date(text: str) -> Optional[str]:
    """Принимает 23.08.2026, 23.08, 2026-08-23 -> 'YYYY-MM-DD'."""
    text = (text or "").strip()
    today = local_now().date()
    for fmt, value in (
        ("%Y-%m-%d", text),
        ("%d.%m.%Y", text),
        ("%Y.%d.%m", f"{today.year}.{text}"),
    ):
        try:
            d = datetime.strptime(value, fmt).date()
        except ValueError:
            continue
        if fmt == "%Y.%d.%m" and d < today:
            d = d.replace(year=today.year + 1)
        return d.isoformat()
    return None


def human_date(iso: str) -> str:
    d = date_cls.fromisoformat(iso[:10])
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"


def services_word(count: int) -> str:
    mod10, mod100 = count % 10, count % 100
    if 11 <= mod100 <= 14 or mod10 == 0 or mod10 >= 5:
        return "служений"
    if mod10 == 1:
        return "служение"
    return "служения"


def missed_services_text(gap: int) -> str:
    if gap <= 0:
        return ""
    if gap == 1:
        return "Ты не служил последнее служение."
    return f"Ты не служил последние {gap} {services_word(gap)}."


def nearest_service_date(team_id: int, today: Optional[date_cls] = None) -> str:
    """Ближайшая дата служения (включая сегодняшний день). Бот ведёт только её."""
    base = today or local_now().date()
    days = set(db.service_days(team_id) or [6])
    for shift in range(0, 8):
        d = base + timedelta(days=shift)
        if d.weekday() in days:
            return d.isoformat()
    return base.isoformat()


def learned_scores(team_id: int, role: str, iso_date: str) -> dict:
    """Веса сигналов по дату служения включительно — будущие даты не протекают в прошлое."""
    target = date_cls.fromisoformat(iso_date[:10])
    half_life = LEARN_HALF_LIFE_DAYS if math.isfinite(LEARN_HALF_LIFE_DAYS) and LEARN_HALF_LIFE_DAYS > 0 else 60.0
    scores: dict = {}
    for sig in db.signals_for_role(team_id, role):
        weight = LEARN_WEIGHTS.get(sig["kind"], 0)
        if not weight:
            continue
        try:
            sig_date = date_cls.fromisoformat((sig["date"] or "")[:10])
        except ValueError:
            continue
        if sig_date > target:
            continue
        days = (target - sig_date).days
        weight *= 0.5 ** (days / half_life)
        if sig["weekday"] == target.weekday():
            weight *= 1.5
        if sig["kind"] in ("manual_remove", "decline"):
            weight = -weight
        scores[sig["person_id"]] = scores.get(sig["person_id"], 0) + weight
    return scores


def _priority_score(gap: int, streak: int, learned: float = 0.0) -> float:
    """Чем выше балл, тем раньше ставим: давно не служил — плюс; серии подряд — минус."""
    influence = LEARN_INFLUENCE if math.isfinite(LEARN_INFLUENCE) else 0.7
    return (
        gap * 100.0
        - 350.0 * max(0, streak)
        - (250.0 if gap == 0 else 0.0)
        + influence * learned * 20.0
    )


def _soft_cost(gap: int, learned: float, streak: int = 0) -> float:
    return -_priority_score(gap, streak, learned)


def _context(team_id: int, iso_date: str) -> dict:
    return {
        "gaps": db.service_gaps(team_id, iso_date),
        "streaks": db.service_streaks(team_id, iso_date),
        "clean_gaps": db.clean_gaps(team_id, iso_date),
    }


def _ranked_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set, mastery: str,
    ctx: Optional[dict] = None, learned: Optional[dict] = None,
) -> list[tuple]:
    role_obj = db.role_by_key(team_id, role)
    if not role_obj:
        return []
    ctx = ctx or _context(team_id, iso_date)
    if learned is None:
        learned = learned_scores(team_id, role, iso_date)
    allow_busy = bool(role_obj.combine and mastery == "responsible")
    gaps, streaks = ctx["gaps"], ctx["streaks"]
    candidates = []
    for p in db.people_for_role(team_id, role, mastery):
        pid = p["id"]
        if pid in declined or (pid in busy and not allow_busy):
            continue
        cost = _soft_cost(gaps.get(pid, 0), learned.get(pid, 0.0), streaks.get(pid, 0))
        candidates.append((p, cost))
    candidates.sort(key=lambda item: (item[1], item[0]["id"]))
    return candidates


def rank_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set = frozenset(),
    mastery: str = "responsible",
) -> list:
    """Кандидаты по навыку: от самого давно не служившего к часто служащим."""
    if role == CLEAN_KEY:
        declined_ids = declined or set()
        rows = [p for p in db.all_people(team_id) if p["active"] and p["id"] not in (set(busy) | set(declined_ids))]
        gaps = db.clean_gaps(team_id, iso_date)
        rows.sort(key=lambda p: (-gaps.get(p["id"], 0), p["id"]))
        return rows
    rnd = random.Random(f"{iso_date}:{role}:{mastery}")
    ranked = _ranked_candidates(team_id, role, iso_date, busy, declined, mastery)
    return [p for p, _ in sorted(ranked, key=lambda item: (item[1] + rnd.random() * 0.01, item[0]["id"]))]


def clean_candidates(
    team_id: int, schedule_id: int, iso_date: str, exclude: Optional[set] = None
) -> list:
    """Кандидаты на уборку: сначала служащие сегодня (давно не убирал), потом остальные."""
    exclude = exclude or set()
    declined = db.declined_people(schedule_id, CLEAN_KEY)
    rows = db.assignments_of(schedule_id)
    serving_today = {
        r["person_id"] for r in rows
        if r["person_id"] and r["kind"] != "clean"
        and r["status"] in {"pending", "confirmed"}
    }
    clean_gaps = db.clean_gaps(team_id, iso_date)
    already_clean = {r["person_id"] for r in rows if r["kind"] == "clean" and r["person_id"]}
    pool = [
        p for p in db.all_people(team_id)
        if p["active"] and p["id"] not in exclude and p["id"] not in already_clean
        and p["id"] not in declined
    ]
    pool.sort(key=lambda p: (
        0 if p["id"] in serving_today else 1,
        -clean_gaps.get(p["id"], 0),
        p["id"],
    ))
    return pool


def manual_candidates(
    team_id: int, role: str, kind: str, iso_date: str, schedule_id: int,
    slot: int, limit: int = 30,
) -> list[tuple]:
    """Для куратора: свободные люди с навыком, стажёры роли и остальные свободные.

    Возвращает (person_row, значок). Любого свободного человека можно поставить
    вручную, стажёра — повысить в ответственные. Отказ не скрывает кандидата
    (помечается «отказ» и снимается явным решением куратора).
    """
    rows = db.assignments_of(schedule_id)
    role_obj = db.role_by_key(team_id, role)
    combine = bool(role_obj and role_obj.combine) or role == CLEAN_KEY
    busy = set()
    same_role_people = set()
    declined = db.declined_people(schedule_id)
    for a in rows:
        if not a["person_id"] or a["status"] not in {"pending", "confirmed"}:
            continue
        other = db.role_by_key(team_id, a["role"])
        other_combine = bool(other and other.combine) or a["kind"] == "clean"
        if a["role"] == role and a["kind"] == kind:
            if a["slot"] == slot:
                continue
            same_role_people.add(a["person_id"])
        elif not combine and not other_combine:
            busy.add(a["person_id"])

    skilled = (
        {p["id"] for p in db.people_for_role(team_id, role, kind)}
        if kind in {"responsible", "trainee"} else set()
    )
    trainees = {p["id"] for p in db.people_for_role(team_id, role, "trainee")} if role != CLEAN_KEY else set()
    ctx = _context(team_id, iso_date)

    out = []
    for p in db.all_people(team_id):
        if not p["active"] or p["id"] in busy or p["id"] in same_role_people:
            continue
        pid = p["id"]
        gap, streak = ctx["gaps"].get(pid, 0), ctx["streaks"].get(pid, 0)
        if role == CLEAN_KEY:
            tier, badge = 0, ""
        elif pid in skilled:
            tier, badge = 0, ""
        elif kind == "responsible" and pid in trainees:
            tier, badge = 1, " · 🌱 повысить"
        else:
            tier, badge = 2, " · без навыка"
        score = _priority_score(gap, streak)
        out.append((tier, 0 if pid not in declined else 1, -score, p["name"], p, badge, pid in declined))
    out.sort(key=lambda item: (item[0], item[1], item[2], item[3].lower()))
    result = []
    for _t, _d, _s, _n, p, badge, is_declined in out[:limit]:
        tag = badge + (" · отказ" if is_declined and role != CLEAN_KEY else "")
        result.append((p, tag))
    return result


def role_display(team_id: int, role_key: str) -> str:
    role = db.role_by_key(team_id, role_key)
    return f"{role.emoji} {role.title}" if role else role_key


def explain(team_id: int, role: str, iso_date: str, person_id: int) -> str:
    learned = learned_scores(team_id, role, iso_date).get(person_id, 0)
    if learned > 0.3:
        return "ты сам его сюда ставил"
    if learned < -0.3:
        return "ты его отсюда убирал или он отказывался"
    return ""


class _MinCostFlow:
    def __init__(self, size: int):
        self.graph = [[] for _ in range(size)]

    def add(self, u: int, v: int, capacity: int, cost: float):
        cost = float(cost)
        if not math.isfinite(cost):
            cost = 1e9
        forward = [v, len(self.graph[v]), capacity, cost]
        backward = [u, len(self.graph[u]), 0, -cost]
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def _initial_potentials(self, source: int) -> list:
        n = len(self.graph)
        dist = [float("inf")] * n
        dist[source] = 0
        for _ in range(n - 1):
            changed = False
            for u in range(n):
                if dist[u] == float("inf"):
                    continue
                for edge in self.graph[u]:
                    if edge[2] and dist[edge[0]] > dist[u] + edge[3]:
                        dist[edge[0]] = dist[u] + edge[3]
                        changed = True
            if not changed:
                break
        return [0 if d == float("inf") else d for d in dist]

    def run(self, source: int, sink: int, limit: int) -> int:
        # Дейкстра по потенциалам: SPFA по остаточной сети на равных
        # стоимостях мог оставлять цикл в previous и зависать на разборе пути.
        potential = self._initial_potentials(source)
        flow = 0
        while flow < limit:
            dist = [float("inf")] * len(self.graph)
            previous = [None] * len(self.graph)
            settled = [False] * len(self.graph)
            dist[source] = 0
            heap = [(0.0, source)]
            while heap:
                d, u = heapq.heappop(heap)
                if settled[u] or d > dist[u]:
                    continue
                settled[u] = True
                for i, edge in enumerate(self.graph[u]):
                    if not edge[2] or settled[edge[0]]:
                        continue
                    nd = d + edge[3] + potential[u] - potential[edge[0]]
                    if nd < dist[edge[0]]:
                        dist[edge[0]] = nd
                        previous[edge[0]] = (u, i)
                        heapq.heappush(heap, (nd, edge[0]))
            if dist[sink] == float("inf"):
                break
            for v, d in enumerate(dist):
                if d != float("inf"):
                    potential[v] += d
            step = limit - flow
            v = sink
            while v != source:
                u, i = previous[v]
                step = min(step, self.graph[u][i][2])
                v = u
            v = sink
            while v != source:
                u, i = previous[v]
                edge = self.graph[u][i]
                edge[2] -= step
                self.graph[edge[0]][edge[1]][2] += step
                v = u
            flow += step
        return flow


def _match_slots(
    team_id: int, slots: list[tuple[object, str]], iso_date: str,
    busy: set, declined: set, kind: str, ctx: Optional[dict] = None,
    learned_cache: Optional[dict] = None,
) -> dict:
    """Назначить людей на слоты с максимальным покрытием и минимальной стоимостью."""
    if not slots:
        return {}
    ctx = ctx or _context(team_id, iso_date)
    cache = learned_cache if learned_cache is not None else {}
    people = {}
    role_candidates = {}
    for _, role_key in slots:
        if role_key in role_candidates:
            continue
        if role_key not in cache:
            cache[role_key] = learned_scores(team_id, role_key, iso_date)
        role_candidates[role_key] = _ranked_candidates(
            team_id, role_key, iso_date, busy, declined, kind, ctx=ctx, learned=cache[role_key]
        )
        for p, _ in role_candidates[role_key]:
            people[p["id"]] = p

    slot_nodes = {key: i + 1 for i, (key, _) in enumerate(slots)}
    person_nodes = {pid: len(slot_nodes) + i + 1 for i, pid in enumerate(people)}
    sink = len(slot_nodes) + len(person_nodes) + 1
    flow = _MinCostFlow(sink + 1)
    source = 0
    edges = []
    for key, role_key in slots:
        slot_node = slot_nodes[key]
        flow.add(source, slot_node, 1, 0)
        for person, cost in role_candidates[role_key]:
            edges.append((key, person["id"], flow.add(slot_node, person_nodes[person["id"]], 1, cost)))
    for pid, node in person_nodes.items():
        flow.add(node, sink, 1, 0)
    flow.run(source, sink, len(slots))

    assigned = {}
    for key, pid, edge in edges:
        if edge[2] == 0:
            assigned[key] = pid
    return assigned


def _is_protected(a, keep_confirmed: bool) -> bool:
    if a["reserved"]:
        return True
    if not keep_confirmed:
        return False
    if a["source"] == "curator" or a["status"] == "confirmed":
        return True
    return a["asked_at"] is not None


def _next_free_slot_int(used_slots: set[int]) -> int:
    slot = 0
    while slot in used_slots:
        slot += 1
    used_slots.add(slot)
    return slot


def _clean_desired_rows(
    team_id: int, schedule_id: int, iso_date: str, existing: list,
    keep_confirmed: bool, serving_today: set[int],
) -> list[dict]:
    clean_role = db.role_by_key(team_id, CLEAN_KEY)
    if not clean_role:
        return []
    clean_existing = [a for a in existing if a["kind"] == "clean" and a["role"] == CLEAN_KEY]
    clean_declined = db.declined_people(schedule_id, CLEAN_KEY)
    used_slots = {a["slot"] for a in clean_existing}
    kept_people = set()
    rows: list[dict] = []
    for a in clean_existing:
        protect = a["reserved"] or a["status"] == "confirmed" or (
            keep_confirmed and a["asked_at"] is not None
        )
        if protect:
            rows.append({
                "role": CLEAN_KEY, "kind": "clean", "slot": a["slot"],
                "person_id": a["person_id"], "status": a["status"],
                "reserved": bool(a["reserved"]), "source": a["source"],
            })
            if a["person_id"]:
                kept_people.add(a["person_id"])
    clean_gaps = db.clean_gaps(team_id, iso_date)
    pool = [
        p for p in db.all_people(team_id)
        if p["active"] and p["id"] not in kept_people and p["id"] not in clean_declined
    ]
    pool.sort(key=lambda p: (
        0 if p["id"] in serving_today else 1,
        -clean_gaps.get(p["id"], 0),
        p["id"],
    ))
    need = max(0, clean_role.slots - len(kept_people))
    for p in pool[:need]:
        rows.append({
            "role": CLEAN_KEY, "kind": "clean", "slot": _next_free_slot_int(used_slots),
            "person_id": p["id"], "status": "pending",
            "reserved": False, "source": "auto",
        })
    return rows


def build_draft(team_id: int, iso_date: str, keep_confirmed: bool = False) -> int:
    """Собрать/пересобрать назначения одной транзакцией, сохраняя id и вопросы людей.

    Статус расписания не меняет: его задаёт вызывающий. Подтверждённые,
    забронированные, ручные и уже заданные вопросы (при keep_confirmed) остаются
    на своих местах с прежними id и кнопками.
    """
    schedule_id = db.create_schedule(team_id, iso_date)
    roles = [r for r in db.roles_for_team(team_id) if r.key != CLEAN_KEY]
    role_map = {r.key: r for r in roles}
    existing = db.assignments_of(schedule_id)
    ctx = _context(team_id, iso_date)
    learned_cache: dict[str, dict] = {}
    desired: list[dict] = []
    slot_owner: dict[tuple[str, int], int] = {}
    blocked_empty: set[tuple[str, int]] = set()

    def put(key_role: str, key_kind: str, slot: int, person_id, status: str, reserved: bool, source: str):
        desired.append({
            "role": key_role, "kind": key_kind, "slot": slot,
            "person_id": person_id, "status": status,
            "reserved": reserved, "source": source,
        })

    protected_resp = []
    protected_trainee = []
    for a in existing:
        if a["kind"] == "clean":
            continue
        if _is_protected(a, keep_confirmed):
            if a["kind"] == "responsible":
                protected_resp.append(a)
            else:
                protected_trainee.append(a)

    for a in protected_resp:
        r_obj = role_map.get(a["role"])
        if r_obj is None:
            continue
        if a["person_id"] and (a["role"], a["slot"]) not in slot_owner:
            slot_owner[(a["role"], a["slot"])] = a["person_id"]
            put(a["role"], "responsible", a["slot"], a["person_id"], a["status"], bool(a["reserved"]), a["source"])
        elif not a["person_id"] and a["reserved"]:
            blocked_empty.add((a["role"], a["slot"]))
            put(a["role"], "responsible", a["slot"], None, "vacant", True, a["source"])

    declined_all = db.declined_people(schedule_id)
    busy_noncombine = {
        pid for (rk, _sl), pid in slot_owner.items() if not role_map[rk].combine
    }

    normal_slots = [
        ((role.key, slot), role.key)
        for role in roles if not role.combine
        for slot in range(role.slots)
        if (role.key, slot) not in slot_owner and (role.key, slot) not in blocked_empty
    ]
    matched = _match_slots(
        team_id, normal_slots, iso_date, busy_noncombine, declined_all,
        "responsible", ctx=ctx, learned_cache=learned_cache,
    )
    for key, role_key in normal_slots:
        pid = matched.get(key)
        put(role_key, "responsible", key[1], pid, "pending" if pid else "vacant", False, "auto")

    for role in roles:
        if not role.combine:
            continue
        used = {pid for (rk, _s), pid in slot_owner.items() if rk == role.key}
        for slot in range(role.slots):
            if (role.key, slot) in slot_owner or (role.key, slot) in blocked_empty:
                continue
            candidates = rank_candidates(
                team_id, role.key, iso_date, set(), declined_all | used, mastery="responsible"
            )
            pid = candidates[0]["id"] if candidates else None
            if pid:
                used.add(pid)
            put(role.key, "responsible", slot, pid, "pending" if pid else "vacant", False, "auto")

    leads_by_role: dict[str, int] = {r.key: 0 for r in roles}
    used_trainee_slots: dict[str, set[int]] = {r.key: set() for r in roles}
    kept_trainees_by_role: dict[str, int] = {r.key: 0 for r in roles}
    busy_trainee = {
        d["person_id"] for d in desired
        if d["kind"] == "responsible" and d["person_id"] and not role_map[d["role"]].combine
    }
    for a in protected_trainee:
        if a["role"] not in role_map:
            continue
        used_trainee_slots[a["role"]].add(a["slot"])
        put(a["role"], "trainee", a["slot"], a["person_id"], a["status"], bool(a["reserved"]), a["source"])
        if a["person_id"]:
            kept_trainees_by_role[a["role"]] += 1
            busy_trainee.add(a["person_id"])

    for d in desired:
        if d["kind"] == "responsible" and d["person_id"]:
            leads_by_role[d["role"]] = leads_by_role.get(d["role"], 0) + 1

    trainee_specs = []
    for role in roles:
        missing_n = max(0, leads_by_role.get(role.key, 0) - kept_trainees_by_role.get(role.key, 0))
        for _ in range(missing_n):
            slot = _next_free_slot_int(used_trainee_slots[role.key])
            trainee_specs.append(((role.key, slot, "t"), role.key))
    matched_t = _match_slots(
        team_id, trainee_specs, iso_date, busy_trainee, declined_all,
        "trainee", ctx=ctx, learned_cache=learned_cache,
    )
    for key, role_key in trainee_specs:
        pid = matched_t.get(key)
        put(role_key, "trainee", key[1], pid, "pending" if pid else "vacant", False, "auto")
        if pid:
            busy_trainee.add(pid)

    serving_today = {
        d["person_id"] for d in desired
        if d["kind"] != "clean" and d["person_id"] and d["status"] in {"pending", "confirmed"}
    }
    desired.extend(_clean_desired_rows(
        team_id, schedule_id, iso_date, existing, keep_confirmed, serving_today
    ))
    db.sync_draft_assignments(schedule_id, desired)
    return schedule_id


def _set_desired_person(desired_by_key: dict, role_key: str, slot: int, pid, status: str, reserved: bool, source: str):
    desired_by_key[(role_key, "responsible", slot)] = {
        "role": role_key, "kind": "responsible", "slot": slot,
        "person_id": pid, "status": status, "reserved": reserved, "source": source,
    }


def auto_assign_responsible(schedule_id: int) -> list[str]:
    """Перед публикацией закрыть пустые роли ответственными или стажёрами этой роли.

    Подтверждённые, бронь и люди на уже предложенных pending-слотах остаются на
    своих местах и получают confirmed (их уведомляет publish_schedule). Пустые
    слоты сначала добираются ответственными по навыку, затем свободными стажёрами
    этой роли. Уборка добирается приглашёнными pending, не подтверждая её за людей.
    """
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    team_id, iso_date = sched["team_id"], sched["date"]
    roles = [r for r in db.roles_for_team(team_id) if r.key != CLEAN_KEY]
    role_map = {r.key: r for r in roles}
    existing = db.assignments_of(schedule_id)
    ctx = _context(team_id, iso_date)
    learned_cache: dict[str, dict] = {}
    declined_all = db.declined_people(schedule_id)
    active_person_ids = {p["id"] for p in db.all_people(team_id) if p["active"]}

    desired_by_key: dict = {}
    for role in roles:
        for slot in range(role.slots):
            row = next(
                (a for a in existing if a["kind"] == "responsible" and a["role"] == role.key and a["slot"] == slot),
                None,
            )
            pid = row["person_id"] if row else None
            keep_pid = (
                pid is not None
                and (row["status"] in {"pending", "confirmed"} or row["reserved"])
                and pid in active_person_ids and pid not in declined_all
            )
            if keep_pid:
                _set_desired_person(desired_by_key, role.key, slot, pid, "confirmed", bool(row["reserved"]), row["source"])
            elif row and row["reserved"]:
                _set_desired_person(desired_by_key, role.key, slot, None, "vacant", True, row["source"])
            else:
                _set_desired_person(desired_by_key, role.key, slot, None, "vacant", False, row["source"] if row else "auto")

    for row in existing:
        r_obj = role_map.get(row["role"])
        if row["kind"] == "responsible" and r_obj and row["slot"] >= r_obj.slots and (row["reserved"] or row["status"] == "confirmed"):
            _set_desired_person(desired_by_key, row["role"], row["slot"], row["person_id"], "confirmed", bool(row["reserved"]), row["source"])

    trainee_work: dict = {}
    for a in existing:
        if a["kind"] == "trainee" and a["role"] != CLEAN_KEY and a["role"] in role_map:
            trainee_work[(a["role"], "trainee", a["slot"])] = {
                "role": a["role"], "kind": "trainee", "slot": a["slot"],
                "person_id": a["person_id"], "status": a["status"],
                "reserved": bool(a["reserved"]), "source": a["source"],
            }

    def noncombine_busy() -> set[int]:
        return {
            d["person_id"] for d in list(desired_by_key.values()) + list(trainee_work.values())
            if d["person_id"] and d["role"] in role_map and not role_map[d["role"]].combine
        }

    normal_open = [
        ((role.key, slot), role.key)
        for role in roles if not role.combine
        for slot in range(role.slots)
        if desired_by_key[(role.key, "responsible", slot)]["person_id"] is None
        and not desired_by_key[(role.key, "responsible", slot)]["reserved"]
    ]
    busy_nc = noncombine_busy()
    matched = _match_slots(
        team_id, normal_open, iso_date, busy_nc, declined_all, "responsible",
        ctx=ctx, learned_cache=learned_cache,
    )
    for key, role_key in normal_open:
        pid = matched.get(key)
        if pid:
            _set_desired_person(desired_by_key, role_key, key[1], pid, "confirmed", False, "auto")
            busy_nc.add(pid)

    for role in roles:
        if not role.combine:
            continue
        used_here = {
            d["person_id"] for d in desired_by_key.values()
            if d["role"] == role.key and d["person_id"]
        }
        for slot in range(role.slots):
            entry = desired_by_key[(role.key, "responsible", slot)]
            if entry["person_id"] or entry["reserved"]:
                continue
            cache_learned = learned_cache.setdefault(role.key, learned_scores(team_id, role.key, iso_date))
            cands = _ranked_candidates(
                team_id, role.key, iso_date, set(), declined_all | used_here, "responsible",
                ctx=ctx, learned=cache_learned,
            )
            pid = cands[0][0]["id"] if cands else None
            _set_desired_person(desired_by_key, role.key, slot, pid, "confirmed" if pid else "vacant", False, "auto")
            if pid:
                used_here.add(pid)

    # Повышение свободных небронированных стажёров этой роли на оставшиеся пустые места
    for role in roles:
        for slot in range(role.slots):
            entry = desired_by_key[(role.key, "responsible", slot)]
            if entry["person_id"] is not None or entry["reserved"]:
                continue
            trainee_busy = noncombine_busy() - {
                a["person_id"] for a in existing
                if a["kind"] == "trainee" and a["role"] == role.key
                and not a["reserved"] and a["person_id"]
            }
            if not role.combine:
                cands = _ranked_candidates(
                    team_id, role.key, iso_date, trainee_busy, declined_all, "trainee",
                    ctx=ctx, learned=learned_cache.setdefault(role.key, learned_scores(team_id, role.key, iso_date)),
                )
            else:
                cands = _ranked_candidates(
                    team_id, role.key, iso_date, set(), declined_all, "trainee",
                    ctx=ctx, learned=learned_cache.setdefault(role.key, learned_scores(team_id, role.key, iso_date)),
                )
            chosen = next(
                (p["id"] for p, _ in cands
                 if not (role.combine and p["id"] in {d["person_id"] for d in trainee_work.values() if d["role"] == role.key and d["person_id"]})),
                None,
            )
            if not chosen:
                continue
            for tkey in list(trainee_work):
                t_entry = trainee_work[tkey]
                if t_entry["person_id"] == chosen and not t_entry["reserved"]:
                    del trainee_work[tkey]
            _set_desired_person(desired_by_key, role.key, slot, chosen, "confirmed", False, "auto")

    desired = list(desired_by_key.values()) + list(trainee_work.values())
    missing = [
        role.key for role in roles
        if any(
            desired_by_key[(role.key, "responsible", slot)]["person_id"] is None
            for slot in range(role.slots)
        )
    ]
    serving_today = {
        d["person_id"] for d in desired
        if d["kind"] != "clean" and d["person_id"] and d["status"] in {"pending", "confirmed"}
    }
    desired.extend(_clean_desired_rows(team_id, schedule_id, iso_date, existing, True, serving_today))
    db.sync_draft_assignments(schedule_id, desired)
    return missing


def open_slots(schedule_id: int, role: str) -> list[int]:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    role_obj = db.role_by_key(sched["team_id"], role)
    if not role_obj or role == CLEAN_KEY:
        return []
    rows = {
        a["slot"]: a for a in db.assignments_of(schedule_id)
        if a["role"] == role and a["kind"] == "responsible"
    }
    return [
        slot for slot in range(role_obj.slots)
        if slot not in rows
        or (rows[slot]["status"] != "confirmed" and not rows[slot]["reserved"])
    ]


def _mention(row) -> str:
    if row["username"]:
        return f"{row['name']} @{row['username']}"
    return row["name"]


def _who(a) -> str:
    return _mention(a) if a["person_id"] else "— нужен человек —"


def render(schedule_id: int, draft: bool = False) -> str:
    sched = db.get_schedule_by_id(schedule_id)
    rows = db.assignments_of(schedule_id)
    by_role: dict = {}
    clean_rows: list = []
    for row in rows:
        if row["kind"] == "clean" or row["role"] == CLEAN_KEY:
            clean_rows.append(row)
        else:
            by_role.setdefault(row["role"], []).append(row)

    start = db.service_start_for(sched["team_id"], sched["date"])
    header = f"РАСПИСАНИЕ НА {human_date(sched['date'])}"
    if start:
        header += f" · {start}"
    lines = [header, ""]
    for role in db.roles_for_team(sched["team_id"]):
        if role.key == CLEAN_KEY:
            continue
        items = sorted(
            by_role.get(role.key, []), key=lambda r: (r["kind"] != "responsible", r["slot"])
        )
        leads = [a for a in items if a["kind"] == "responsible"]
        trainees = [a for a in items if a["kind"] == "trainee"]
        if not draft:
            trainees = [a for a in trainees if a["person_id"]]
        if not leads and not trainees:
            continue
        if len(leads) == 1 and role.slots == 1:
            a = leads[0]
            lines.append(f"{role.emoji} {role.title} • {_who(a)}{_status_mark(a, draft)}")
        else:
            lines.append(f"{role.emoji} {role.plural}: ")
            for a in leads:
                lines.append(f"    • {_who(a)}{_status_mark(a, draft)}")
        for a in trainees:
            lines.append(f"    ↳ стажёр: {_who(a)}{_status_mark(a, draft)}")
        lines.append("")

    clean_role = db.role_by_key(sched["team_id"], CLEAN_KEY)
    if clean_role:
        shown_clean = [
            a for a in clean_rows
            if a["person_id"] and (draft or a["status"] == "confirmed")
        ]
        if draft or shown_clean or clean_role.slots > 0:
            lines.append("🧹 Уборка после служения:")
            if shown_clean:
                for a in sorted(shown_clean, key=lambda r: r["slot"]):
                    lines.append(f"    • {_mention(a)}{_status_mark(a, draft) if draft else ''}")
            elif not draft:
                lines.append("    • пока никто не записался — нажми кнопку «🧹 Могу на уборку» ниже")
            if not draft and clean_role.slots > 0:
                left = max(0, clean_role.slots - len(shown_clean))
                if left:
                    lines.append(f"    Нужно ещё желающих: {left} — кнопка «🧹 Могу на уборку» ниже")
            lines.append("")

    if sched["description"]:
        lines.extend(["", sched["description"]])
    text = "\n".join(lines).rstrip()
    return text[:4050].rstrip()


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
    hints = []
    for role in db.roles_for_team(team_id):
        if role.key == CLEAN_KEY:
            continue
        counts: dict = {}
        names: dict = {}
        for sig in db.signals_for_role(team_id, role.key):
            if sig["kind"] != "manual_add":
                continue
            counts[sig["person_id"]] = counts.get(sig["person_id"], 0) + 1
            names[sig["person_id"]] = sig["name"]
        for pid, n in counts.items():
            if n >= 2 and db.skill_level(pid, role.key) == "trainee":
                hints.append((role, names[pid], n))
    return hints


def learned_summary(team_id: int) -> list:
    today = local_now().date().isoformat()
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


def service_sheet_text(schedule_id: int) -> str:
    """Лист служения: кто занят/свободен сегодня, отдых, серия подряд и нагрузка за месяц."""
    from access import esc

    sched = db.get_schedule_by_id(schedule_id)
    team_id, iso = sched["team_id"], sched["date"]
    today_dt = date_cls.fromisoformat(iso)
    month_first = today_dt.replace(day=1).isoformat()
    stats = {r["id"]: r for r in db.people_service_stats(team_id, iso, month_first)}
    gaps = db.service_gaps(team_id, iso)
    streaks = db.service_streaks(team_id, iso)
    rows = db.assignments_of(schedule_id)
    roles = {r.key: r for r in db.roles_for_team(team_id)}
    declined_ids = db.declined_people(schedule_id)

    media_by_person: dict[int, list] = {}
    clean_by_person: dict[int, list] = {}
    for a in rows:
        if not a["person_id"] or a["status"] not in {"pending", "confirmed"}:
            continue
        if a["kind"] == "clean" or a["role"] == CLEAN_KEY:
            clean_by_person.setdefault(a["person_id"], []).append(a)
        else:
            media_by_person.setdefault(a["person_id"], []).append(a)

    people = [p for p in db.all_people(team_id) if p["active"]]
    busy_count = sum(1 for p in people if p["id"] in media_by_person)
    free_count = sum(1 for p in people if p["id"] not in media_by_person and p["id"] not in declined_ids)
    dec_count = sum(1 for p in people if p["id"] in declined_ids and p["id"] not in media_by_person)
    c_clean = sum(1 for a in rows if a["kind"] == "clean" and a["status"] == "confirmed" and a["person_id"])

    lines = [
        f"📊 Лист служения · {human_date(iso)} ({_WEEKDAY_NAMES[today_dt.weekday()]})",
        f"Служит в ролях: {busy_count} из {len(people)} · Свободны: {free_count} · Отказались: {dec_count}",
        "",
    ]
    ordered = sorted(
        people,
        key=lambda p: (
            0 if p["id"] in media_by_person else 1,
            -gaps.get(p["id"], 0),
            p["name"].lower(),
        ),
    )
    for p in ordered:
        pid = p["id"]
        name = esc(p["name"])
        m_list = media_by_person.get(pid, [])
        c_list = clean_by_person.get(pid, [])
        clean_suffix = " + 🧹" if c_list else ""
        if m_list:
            parts = []
            for a in m_list:
                ro = roles.get(a["role"])
                title = ro.title if ro else a["role"]
                mark = "✅" if a["status"] == "confirmed" else "⏳"
                kind_note = "🌱" if a["kind"] == "trainee" else ""
                parts.append(f"{kind_note}{title} {mark}")
            lines.append(f"🔵 {name} — {', '.join(parts)}{clean_suffix}")
        elif pid in declined_ids:
            lines.append(f"⛔ {name} — отказался сегодня{clean_suffix}")
        else:
            lines.append(f"🟢 {name} — свободен, можно ставить{clean_suffix}")
        st = stats.get(pid)
        month_n = st["served_month"] if st else 0
        clean_m = st["clean_month"] if st else 0
        lines.append(
            f"   не служил {gaps.get(pid, 0)} {services_word(gaps.get(pid, 0))} · "
            f"подряд {streaks.get(pid, 0)} · в мес. {month_n} · уборок {clean_m}"
        )

    lines += [
        "",
        "🟢 можно ставить на свободную роль (стажёра можно повысить)",
        "«не служил» — сколько служений пропустил; «подряд» — сколько подряд уже служит.",
        f"Уборку подтвердили: {c_clean}.",
    ]
    return "\n".join(lines)
