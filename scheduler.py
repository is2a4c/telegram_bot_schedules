"""Алгоритм составления расписания и его текстовое оформление. Всё per-команда."""
import heapq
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
    d = date_cls.fromisoformat(iso)
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"


def services_word(count: int) -> str:
    mod10, mod100 = count % 10, count % 100
    if 11 <= mod100 <= 14 or mod10 == 0 or mod10 >= 5:
        return "служений"
    if mod10 == 1:
        return "служение"
    return "служения"


def missed_services_text(gap: int) -> str:
    """Единая формулировка серии пропусков для сообщений человеку."""
    if gap <= 0:
        return ""
    if gap == 1:
        return "Ты не служил последнее служение."
    return f"Ты не служил последние {gap} {services_word(gap)}."


def learned_scores(team_id: int, role: str, iso_date: str) -> dict:
    target = date_cls.fromisoformat(iso_date)
    scores: dict = {}
    for sig in db.signals_for_role(team_id, role):
        weight = LEARN_WEIGHTS.get(sig["kind"], 0)
        if not weight:
            continue
        days = abs((target - date_cls.fromisoformat(sig["date"])).days)
        weight *= 0.5 ** (days / LEARN_HALF_LIFE_DAYS)
        if sig["weekday"] == target.weekday():
            weight *= 1.5
        if sig["kind"] in ("manual_remove", "decline"):
            weight = -weight
        scores[sig["person_id"]] = scores.get(sig["person_id"], 0) + weight
    return scores


def _soft_cost(gap: int, learned: float) -> float:
    return -gap * 1000 - LEARN_INFLUENCE * learned


def _ranked_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set, mastery: str
) -> list[tuple]:
    gaps = db.service_gaps(team_id, iso_date)
    learned = learned_scores(team_id, role, iso_date)
    role_obj = db.role_by_key(team_id, role)
    allow_busy = bool(role_obj and role_obj.combine)
    candidates = []
    for p in db.people_for_role(team_id, role, mastery):
        if p["id"] in declined or (p["id"] in busy and not allow_busy):
            continue
        cost = _soft_cost(gaps.get(p["id"], 0), learned.get(p["id"], 0))
        candidates.append((p, cost))
    candidates.sort(key=lambda item: (item[1], item[0]["id"]))
    return candidates


def rank_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set = frozenset(),
    mastery: str = "responsible",
) -> list:
    """Кандидаты от самого давно не служившего к более недавнему."""
    rnd = random.Random(f"{iso_date}:{role}:{mastery}")
    ranked = _ranked_candidates(team_id, role, iso_date, busy, declined, mastery)
    return [p for p, _ in sorted(ranked, key=lambda item: (item[1] + rnd.random() * 0.01, item[0]["id"]))]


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
    busy: set, declined: set, kind: str,
) -> dict:
    """Назначить людей на слоты с максимальным покрытием и минимальной стоимостью."""
    if not slots:
        return {}
    people = {}
    role_candidates = {}
    for _, role_key in slots:
        if role_key in role_candidates:
            continue
        role_candidates[role_key] = _ranked_candidates(
            team_id, role_key, iso_date, busy, declined, kind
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


def _responsible_slots(assignments: list, roles: list, keep_confirmed: bool) -> tuple[list, set]:
    role_keys = {role.key for role in roles}
    fixed = {
        (a["role"], a["slot"]): a["person_id"]
        for a in assignments
        if a["role"] in role_keys and a["kind"] == "responsible" and a["person_id"]
        and (a["reserved"] or (keep_confirmed and a["status"] == "confirmed"))
    }
    slots = [
        ((role.key, slot), role.key)
        for role in roles
        for slot in range(role.slots)
        if (role.key, slot) not in fixed
    ]
    busy = set(fixed.values()) | {
        a["person_id"] for a in assignments
        if a["kind"] == "trainee" and a["person_id"]
        and (a["reserved"] or (keep_confirmed and a["status"] == "confirmed"))
    }
    return slots, busy


def _fill_combine_slots(
    schedule_id: int, team_id: int, iso_date: str, combine_roles: list,
    declined: set, keep_confirmed: bool, confirm: bool,
) -> list[str]:
    """Заполнить роли с совмещением: их можно ставить и уже занятым в этот день."""
    assignments = db.assignments_of(schedule_id)
    missing = []
    for role in combine_roles:
        fixed = {
            a["slot"]: a["person_id"] for a in assignments
            if a["role"] == role.key and a["kind"] == "responsible" and a["person_id"]
            and 0 <= a["slot"] < role.slots
            and (a["reserved"] or (keep_confirmed and a["status"] == "confirmed"))
        }
        used = set(fixed.values())
        for slot in range(role.slots):
            if slot in fixed:
                continue
            candidates = rank_candidates(
                team_id, role.key, iso_date, set(), declined | used, mastery="responsible",
            )
            person_id = candidates[0]["id"] if candidates else None
            if person_id:
                used.add(person_id)
                db.put_assignment(
                    schedule_id, role.key, slot, person_id,
                    "confirmed" if confirm else "pending",
                )
            else:
                db.put_assignment(schedule_id, role.key, slot, None, "vacant")
                if role.key not in missing:
                    missing.append(role.key)
    return missing


def build_draft(team_id: int, iso_date: str, keep_confirmed: bool = False) -> int:
    """Собрать черновик с глобальным распределением ответственных и стажёров."""
    schedule_id = db.create_schedule(team_id, iso_date)
    roles = db.roles_for_team(team_id)
    db.prune_responsible_slots(schedule_id, roles)
    assignments = db.assignments_of(schedule_id)
    normal_roles = [r for r in roles if not r.combine]
    combine_roles = [r for r in roles if r.combine]
    slots, busy = _responsible_slots(assignments, normal_roles, keep_confirmed)
    declined = db.declined_people(schedule_id)
    assigned = _match_slots(team_id, slots, iso_date, busy, declined, "responsible")
    for (role_key, slot), _ in slots:
        person_id = assigned.get((role_key, slot))
        db.put_assignment(schedule_id, role_key, slot, person_id, "pending" if person_id else "vacant")
    if combine_roles:
        _fill_combine_slots(
            schedule_id, team_id, iso_date, combine_roles,
            declined, keep_confirmed, confirm=False,
        )

    db.prune_trainees(schedule_id, keep_confirmed)
    assignments = db.assignments_of(schedule_id)
    leads_by_role: dict[str, int] = {}
    busy = set()
    for a in assignments:
        if a["person_id"]:
            busy.add(a["person_id"])
        if a["kind"] == "responsible" and a["person_id"]:
            leads_by_role[a["role"]] = leads_by_role.get(a["role"], 0) + 1
    db.prune_excess_trainees(schedule_id, leads_by_role)
    assignments = db.assignments_of(schedule_id)

    # На одного ответственного автоматически добавляем одного стажёра к роли.
    specs = []
    for role in roles:
        kept = sum(
            1 for a in assignments
            if a["role"] == role.key and a["kind"] == "trainee" and a["person_id"]
            and (a["reserved"] or (keep_confirmed and a["status"] == "confirmed"))
        )
        missing_trainees = max(0, leads_by_role.get(role.key, 0) - kept)
        specs.extend([((role.key, i), role.key) for i in range(missing_trainees)])

    matched = _match_slots(team_id, specs, iso_date, busy, declined, "trainee")
    for (role_key, idx), _ in specs:
        person_id = matched.get((role_key, idx))
        if person_id:
            db.put_assignment(
                schedule_id, role_key, db.next_trainee_slot(schedule_id, role_key),
                person_id, "pending", kind="trainee",
            )
    db.set_schedule_status(schedule_id, "draft")
    return schedule_id


def auto_assign_responsible(schedule_id: int) -> list[str]:
    """Перед публикацией закрыть неподтверждённые роли без новых вопросов."""
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    roles = db.roles_for_team(sched["team_id"])
    normal_roles = [r for r in roles if not r.combine]
    combine_roles = [r for r in roles if r.combine]
    slots, busy = _responsible_slots(db.assignments_of(schedule_id), normal_roles, True)
    declined = db.declined_people(schedule_id)
    assigned = _match_slots(
        sched["team_id"], slots, sched["date"], busy, declined, "responsible",
    )
    missing = []
    for (role_key, slot), _ in slots:
        person_id = assigned.get((role_key, slot))
        if person_id:
            db.put_assignment(schedule_id, role_key, slot, person_id, "confirmed")
        else:
            db.put_assignment(schedule_id, role_key, slot, None, "vacant")
            if role_key not in missing:
                missing.append(role_key)
    if combine_roles:
        for role_key in _fill_combine_slots(
            schedule_id, sched["team_id"], sched["date"], combine_roles,
            declined, keep_confirmed=True, confirm=True,
        ):
            if role_key not in missing:
                missing.append(role_key)
    for a in db.assignments_of(schedule_id):
        if (a["kind"] == "responsible" and a["reserved"] and a["person_id"]
                and a["status"] == "pending"):
            db.set_assignment_status(a["id"], "confirmed")
    return missing


def open_slots(schedule_id: int, role: str) -> list[int]:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    role_obj = db.role_by_key(sched["team_id"], role)
    if not role_obj:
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
    for row in rows:
        by_role.setdefault(row["role"], []).append(row)

    lines = [f"РАСПИСАНИЕ НА {human_date(sched['date'])}", ""]
    for role in db.roles_for_team(sched["team_id"]):
        items = sorted(
            by_role.get(role.key, []), key=lambda r: (r["kind"] != "responsible", r["slot"])
        )
        leads = [a for a in items if a["kind"] == "responsible"]
        trainees = [a for a in items if a["kind"] == "trainee"]
        if not draft:
            trainees = [a for a in trainees if a["person_id"]]
        if not leads and not trainees:
            continue
        if role.slots == 1 and leads:
            a = leads[0]
            lines.append(f"{role.emoji} {role.title} • {_who(a)}{_status_mark(a, draft)}")
        else:
            lines.append(f"{role.emoji} {role.plural}: ")
            for a in leads:
                lines.append(f"    • {_who(a)}{_status_mark(a, draft)}")
        for a in trainees:
            lines.append(f"    ↳ стажёр: {_who(a)}{_status_mark(a, draft)}")
        lines.append("")
    if sched["description"]:
        lines.extend(["", sched["description"]])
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
            if n >= 2 and db.skill_level(pid, role.key) == "trainee":
                hints.append((role, names[pid], n))
    return hints


def learned_summary(team_id: int) -> list:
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
