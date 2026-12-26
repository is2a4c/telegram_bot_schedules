"""Алгоритм составления расписания, приоритеты, уборка и текстовые представления."""
import heapq
import html
import math
import random
import re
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
        return "событий"
    if mod10 == 1:
        return "событие"
    return "события"




def missed_services_text(gap: int) -> str:
    if gap <= 0:
        return ""
    if gap == 1:
        return "Прошлое событие — без тебя."
    return f"Последние {gap} {services_word(gap)} — без тебя."




def service_started(team_id: int, iso_date: str, now: Optional[datetime] = None) -> bool:
    return db.service_started(team_id, iso_date, now)


def nearest_service_date(team_id: int, today: Optional[date_cls] = None) -> str:
    """Ближайшая ещё не начавшаяся дата; после старта сразу выбирается следующая."""
    base = today or local_now().date()
    days = set(db.service_days(team_id) or [6])
    for shift in range(0, 8):
        d = base + timedelta(days=shift)
        if d.weekday() in days and not (d == base and service_started(team_id, d.isoformat())):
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


def _priority_score(gap: int, streak: int, learned: float = 0.0, total: int = 0) -> float:
    """Сначала давность отдыха, затем серия и общая нагрузка; предпочтения — мягкий поправочный вес."""
    influence = LEARN_INFLUENCE if math.isfinite(LEARN_INFLUENCE) else 0.7
    return (
        gap * 100.0
        - 350.0 * max(0, streak)
        - 1.0 * min(50, max(0, total))
        - (250.0 if gap == 0 else 0.0)
        + influence * learned * 20.0
    )


def _soft_cost(gap: int, learned: float, streak: int = 0, total: int = 0) -> float:
    return -_priority_score(gap, streak, learned, total)


def _context(team_id: int, iso_date: str) -> dict:
    return {
        "gaps": db.service_gaps(team_id, iso_date),
        "streaks": db.service_streaks(team_id, iso_date),
        "totals": db.service_totals(team_id, iso_date),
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
    influence = LEARN_INFLUENCE if math.isfinite(LEARN_INFLUENCE) else 0.7
    candidates = []
    if role_obj.combine and mastery == "responsible":
        # Совмещаемая дополнительная роль: навык не обязателен, приоритет — кто давно не стоял в этой роли.
        r_gaps = db.role_gaps(team_id, role, iso_date)
        for p in db.all_people(team_id):
            pid = p["id"]
            if not p["active"] or pid in declined or pid in busy:
                continue
            cost = -(r_gaps.get(pid, 0) * 100.0 + influence * learned.get(pid, 0.0) * 5.0)
            candidates.append((p, cost))
    else:
        allow_busy = bool(role_obj.combine and mastery == "responsible")
        gaps, streaks, totals = ctx["gaps"], ctx["streaks"], ctx["totals"]
        for p in db.people_for_role(team_id, role, mastery):
            pid = p["id"]
            if pid in declined or (pid in busy and not allow_busy):
                continue
            cost = _soft_cost(
                gaps.get(pid, 0), learned.get(pid, 0.0), streaks.get(pid, 0), totals.get(pid, 0)
            )
            candidates.append((p, cost))
    candidates.sort(key=lambda item: (item[1], item[0]["id"]))
    return candidates




def rank_candidates(
    team_id: int, role: str, iso_date: str, busy: set, declined: set = frozenset(),
    mastery: str = "responsible",
) -> list:
    """Кандидаты: для основных ролей по отдыху, для совмещаемых — кто давно не стоял в этой роли."""
    rnd = random.Random(f"{iso_date}:{role}:{mastery}")
    ranked = _ranked_candidates(team_id, role, iso_date, busy, declined, mastery)
    return [p for p, _ in sorted(ranked, key=lambda item: (item[1] + rnd.random() * 0.01, item[0]["id"]))]






def manual_candidates(
    team_id: int, role: str, kind: str, iso_date: str, schedule_id: int,
    slot: int, limit: int = 30,
) -> list[tuple]:
    """Кандидаты для куратора: навык, стажёры роли и остальные свободные; для combine — по давности роли.

    Любого свободного человека можно поставить вручную. Отказ помечается и перекрывается куратором.
    """
    rows = db.assignments_of(schedule_id)
    roles = db.roles_for_team(team_id)
    role_map = {item.key: item for item in roles}
    role_obj = role_map.get(role)
    combine = bool(role_obj and role_obj.combine)
    busy = set()
    same_role_people = set()
    declined = db.declined_people(schedule_id)
    for a in rows:
        if not a["person_id"] or a["status"] not in {"pending", "confirmed"}:
            continue
        other = role_map.get(a["role"])
        other_combine = bool(other and other.combine)
        if a["role"] == role and a["kind"] == kind:
            if a["slot"] == slot:
                continue
            same_role_people.add(a["person_id"])
        elif not combine and not other_combine:
            busy.add(a["person_id"])

    skilled = (
        {p["id"] for p in db.people_for_role(team_id, role, kind)}
        if kind in {"responsible", "trainee"} and not combine else set()
    )
    trainees = {p["id"] for p in db.people_for_role(team_id, role, "trainee")} if not combine else set()
    ctx = _context(team_id, iso_date)
    r_gaps = db.role_gaps(team_id, role, iso_date) if combine else {}

    out = []
    for p in db.all_people(team_id):
        if not p["active"] or p["id"] in busy or p["id"] in same_role_people:
            continue
        pid = p["id"]
        gap, streak = ctx["gaps"].get(pid, 0), ctx["streaks"].get(pid, 0)
        total = ctx["totals"].get(pid, 0)
        if combine:
            tier, badge = 0, ""
            order_score = -r_gaps.get(pid, 0) * 100
        elif pid in skilled:
            tier, badge = 0, ""
            order_score = -_priority_score(gap, streak, total=total)
        elif kind == "responsible" and pid in trainees:
            tier, badge = 1, " · 🌱 повысить"
            order_score = -_priority_score(gap, streak, total=total)
        else:
            tier, badge = 2, " · без навыка"
            order_score = -_priority_score(gap, streak, total=total)
        out.append((tier, 0 if pid not in declined else 1, order_score, p["name"], p, badge, pid in declined))
    out.sort(key=lambda item: (item[0], item[1], item[2], item[3].lower()))
    result = []
    for _t, _d, _s, _n, p, badge, is_declined in out[:limit]:
        tag = badge + (" · отказ" if is_declined else "")
        result.append((p, tag))
    return result




def role_display(team_id: int, role_key: str) -> str:
    if role_key == "cleaning" and db.role_by_key(team_id, role_key) is None:
        return "🧹 Уборка"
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


def _curator_candidates(team_id: int, role: str, iso_date: str, busy: set, declined: set) -> list:
    """Последний резерв основной роли — только кураторы, отмеченные ответственными за неё."""
    team = db.get_team(team_id)
    tg_ids = ([team["curator_tg_id"]] if team and team["curator_tg_id"] else []) + db.role_curators(team_id, role)
    people = []
    for tg_id in dict.fromkeys(tg_ids):
        person = db.get_person_by_tg_id(tg_id)
        if (person and person["team_id"] == team_id and person["active"]
                and person["id"] not in busy and person["id"] not in declined
                and db.skill_level(person["id"], role) == "responsible"):
            people.append(person)
    ctx = _context(team_id, iso_date)
    return sorted(
        people,
        key=lambda p: -_priority_score(
            ctx["gaps"].get(p["id"], 0), ctx["streaks"].get(p["id"], 0),
            total=ctx["totals"].get(p["id"], 0),
        ),
    )


def cleaning_candidates(team_id: int, iso_date: str, busy: set, declined: set) -> list:
    """Любой активный человек; сначала уже назначенные на основное служение."""
    main = db.get_schedule(team_id, iso_date)
    serving_today = {
        a["person_id"] for a in (db.assignments_of(main["id"]) if main else [])
        if a["person_id"] and a["status"] in {"pending", "confirmed"}
    }
    gaps = db.role_gaps(team_id, db.CLEANING_ROLE, iso_date)
    people = [
        p for p in db.all_people(team_id)
        if p["active"] and p["id"] not in busy and p["id"] not in declined
    ]
    if not people:
        team = db.get_team(team_id)
        curator_id = team["curator_tg_id"] if team else None
        if curator_id:
            person = db.get_person_by_tg_id(curator_id)
            if person is None:
                person = db.get_person(db.add_person_by_tg_id(team_id, curator_id))
            if (person["team_id"] == team_id and person["active"]
                    and person["id"] not in busy and person["id"] not in declined):
                people = [person]
    return sorted(
        people,
        key=lambda p: (p["id"] not in serving_today, -gaps.get(p["id"], 0), p["id"]),
    )


def _build_cleaning_draft(team_id: int, iso_date: str, keep_confirmed: bool) -> int:
    schedule_id = db.create_schedule(team_id, iso_date, kind="cleaning")
    existing = db.assignments_of(schedule_id)
    declined = db.declined_people(schedule_id)
    used = set()
    desired = []

    for row in existing:
        if row["slot"] >= db.CLEANING_SLOTS:
            continue
        if row["role"] != db.CLEANING_ROLE or row["kind"] != "responsible":
            continue
        protected = row["reserved"] or row["status"] == "confirmed" or (
            keep_confirmed and (row["source"] == "curator" or row["asked_at"] is not None)
        )
        if protected and row["person_id"] and row["person_id"] not in used:
            used.add(row["person_id"])
            desired.append({
                "role": db.CLEANING_ROLE, "kind": "responsible", "slot": row["slot"],
                "person_id": row["person_id"], "status": row["status"],
                "reserved": bool(row["reserved"]), "source": row["source"],
            })

    occupied = {row["slot"] for row in desired}
    for slot in range(db.CLEANING_SLOTS):
        if slot in occupied:
            continue
        people = cleaning_candidates(team_id, iso_date, used, declined)
        person_id = people[0]["id"] if people else None
        if person_id:
            used.add(person_id)
        desired.append({
            "role": db.CLEANING_ROLE, "kind": "responsible", "slot": slot,
            "person_id": person_id, "status": "pending" if person_id else "vacant",
            "reserved": False, "source": "auto",
        })
    db.sync_draft_assignments(schedule_id, desired)
    return schedule_id


def build_draft(team_id: int, iso_date: str, keep_confirmed: bool = False, kind: str = "main") -> int:
    """Собрать назначения одной транзакцией, не меняя реальные подтверждения людей."""
    if service_started(team_id, iso_date):
        raise ValueError("Служение уже началось — доступны только итоги")
    if kind == "cleaning":
        return _build_cleaning_draft(team_id, iso_date, keep_confirmed)
    if kind != "main":
        raise ValueError("Неизвестный тип служения")
    schedule_id = db.create_schedule(team_id, iso_date)
    roles = db.roles_for_team(team_id)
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
    combine_keys = {r.key for r in roles if r.combine}
    busy_noncombine = (
        {pid for (rk, _sl), pid in slot_owner.items() if rk not in combine_keys}
        | {a["person_id"] for a in protected_trainee if a["person_id"] and a["status"] in {"pending", "confirmed"}}
    )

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

    promoted = set()
    for entry in desired:
        if entry["kind"] != "responsible" or entry["person_id"] is not None or entry["role"] in combine_keys:
            continue
        role_key = entry["role"]
        busy_now = {
            d["person_id"] for d in desired
            if d["person_id"] and d["role"] not in combine_keys
        }
        trainees = [
            a for a in existing
            if a["kind"] == "trainee" and a["role"] == role_key and a["person_id"]
            and a["person_id"] not in declined_all and a["person_id"] not in promoted
            and (person := db.get_person(a["person_id"])) and person["active"]
        ]
        trainees.sort(key=lambda a: -_priority_score(
            ctx["gaps"].get(a["person_id"], 0), ctx["streaks"].get(a["person_id"], 0),
            total=ctx["totals"].get(a["person_id"], 0),
        ))
        chosen = None
        for trainee in trainees:
            other = [
                d for d in desired
                if d["person_id"] == trainee["person_id"] and d is not entry
            ]
            if any(d["reserved"] or d["status"] == "confirmed" or d["source"] != "auto" for d in other):
                continue
            chosen = trainee
            for other_entry in other:
                other_entry["person_id"] = None
                other_entry["status"] = "vacant"
            break
        if not chosen:
            free_trainees = _ranked_candidates(
                team_id, role_key, iso_date, busy_now, declined_all, "trainee", ctx=ctx,
            )
            if free_trainees:
                entry["person_id"] = free_trainees[0][0]["id"]
                entry["status"] = "pending"
                continue
        if chosen:
            entry["person_id"] = chosen["person_id"]
            entry["status"] = "pending"
            promoted.add(chosen["person_id"])
            continue
        curators = _curator_candidates(team_id, role_key, iso_date, busy_now, declined_all)
        if curators:
            entry["person_id"] = curators[0]["id"]
            entry["status"] = "pending"

    for role in roles:
        if not role.combine:
            continue
        used = {pid for (rk, _s), pid in slot_owner.items() if rk == role.key}
        for slot in range(role.slots):
            if (role.key, slot) in slot_owner or (role.key, slot) in blocked_empty:
                continue
            candidates = _ranked_candidates(
                team_id, role.key, iso_date, used, declined_all, "responsible", ctx=ctx
            )
            pid = candidates[0][0]["id"] if candidates else None
            if pid:
                used.add(pid)
            put(role.key, "responsible", slot, pid, "pending" if pid else "vacant", False, "auto")

    leads_by_role: dict[str, int] = {r.key: 0 for r in roles if not r.combine}
    used_trainee_slots: dict[str, set[int]] = {r.key: set() for r in roles}
    kept_trainees_by_role: dict[str, int] = dict.fromkeys(leads_by_role, 0)
    busy_trainee = {
        d["person_id"] for d in desired
        if d["kind"] == "responsible" and d["person_id"] and d["role"] in leads_by_role and not role_map[d["role"]].combine
    }
    for a in protected_trainee:
        if a["role"] not in leads_by_role or a["person_id"] in promoted:
            continue
        used_trainee_slots[a["role"]].add(a["slot"])
        put(a["role"], "trainee", a["slot"], a["person_id"], a["status"], bool(a["reserved"]), a["source"])
        if a["person_id"]:
            kept_trainees_by_role[a["role"]] += 1
            busy_trainee.add(a["person_id"])

    for d in desired:
        if d["kind"] == "responsible" and d["person_id"] and d["role"] in leads_by_role:
            leads_by_role[d["role"]] += 1

    trainee_specs = []
    for role in roles:
        if role.combine:
            continue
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
        if pid is not None:
            put(role_key, "trainee", key[1], pid, "pending", False, "auto")
            busy_trainee.add(pid)

    db.sync_draft_assignments(schedule_id, desired)
    return schedule_id






def auto_assign_responsible(schedule_id: int) -> list[str]:
    """Перед публикацией закрыть незакрытые роли: ответственными, затем повышением стажёров.

    Бронь и confirmed фиксированы. Остальные слоты (включая совмещаемые) добираются
    подбором; для обычных пустых ролей после ответственных применяется повышение стажёров.
    """
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    team_id, iso_date = sched["team_id"], sched["date"]
    roles = db.roles_for_team(team_id)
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
            if (pid is not None and row and pid in active_person_ids and pid not in declined_all
                    and (row["status"] in {"pending", "confirmed"} or row["reserved"])):
                desired_by_key[(role.key, "responsible", slot)] = {
                    "role": role.key, "kind": "responsible", "slot": slot,
                    "person_id": pid, "status": row["status"],
                    "reserved": bool(row["reserved"]), "source": row["source"],
                }
            elif row and row["reserved"]:
                desired_by_key[(role.key, "responsible", slot)] = {
                    "role": role.key, "kind": "responsible", "slot": slot,
                    "person_id": None, "status": "vacant",
                    "reserved": True, "source": row["source"],
                }

    for row in existing:
        r_obj = role_map.get(row["role"])
        if (row["kind"] == "responsible" and r_obj and row["slot"] >= r_obj.slots
                and (row["reserved"] or row["status"] == "confirmed") and row["person_id"]):
            desired_by_key[(row["role"], "responsible", row["slot"])] = {
                "role": row["role"], "kind": "responsible", "slot": row["slot"],
                "person_id": row["person_id"], "status": "confirmed",
                "reserved": bool(row["reserved"]), "source": row["source"],
            }

    trainee_work: dict = {}
    for a in existing:
        if a["kind"] == "trainee" and a["role"] in role_map:
            trainee_work[(a["role"], "trainee", a["slot"])] = {
                "role": a["role"], "kind": "trainee", "slot": a["slot"],
                "person_id": a["person_id"], "status": a["status"],
                "reserved": bool(a["reserved"]), "source": a["source"],
            }

    combine_keys = {r.key for r in roles if r.combine}

    def noncombine_busy() -> set[int]:
        return {
            d["person_id"] for d in list(desired_by_key.values()) + list(trainee_work.values())
            if d["person_id"] and d["role"] in role_map and d["role"] not in combine_keys
        }

    normal_open = [
        ((role.key, slot), role.key)
        for role in roles if not role.combine
        for slot in range(role.slots)
        if (role.key, "responsible", slot) not in desired_by_key
    ]
    matched = _match_slots(
        team_id, normal_open, iso_date, noncombine_busy(), declined_all, "responsible",
        ctx=ctx, learned_cache=learned_cache,
    )
    for key, role_key in normal_open:
        pid = matched.get(key)
        desired_by_key[(role_key, "responsible", key[1])] = {
            "role": role_key, "kind": "responsible", "slot": key[1],
            "person_id": pid, "status": "pending" if pid else "vacant",
            "reserved": False, "source": "auto",
        }

    for role in roles:
        if not role.combine:
            continue
        used_here = {
            d["person_id"] for d in desired_by_key.values() if d["role"] == role.key and d["person_id"]
        }
        for slot in range(role.slots):
            entry = desired_by_key.get((role.key, "responsible", slot))
            if entry and (entry["person_id"] or entry["reserved"]):
                continue
            cache_learned = learned_cache.setdefault(role.key, learned_scores(team_id, role.key, iso_date))
            cands = _ranked_candidates(
                team_id, role.key, iso_date, used_here, declined_all, "responsible",
                ctx=ctx, learned=cache_learned,
            )
            pid = cands[0][0]["id"] if cands else None
            desired_by_key[(role.key, "responsible", slot)] = {
                "role": role.key, "kind": "responsible", "slot": slot,
                "person_id": pid, "status": "pending" if pid else "vacant",
                "reserved": False, "source": "auto",
            }
            if pid:
                used_here.add(pid)

    for role in roles:
        if role.combine:
            continue
        for slot in range(role.slots):
            entry = desired_by_key.get((role.key, "responsible", slot))
            if not entry or entry["person_id"] is not None or entry["reserved"]:
                continue
            trainee_busy = noncombine_busy() - {
                a["person_id"] for a in existing
                if a["kind"] == "trainee" and a["role"] == role.key
                and not a["reserved"] and a["person_id"]
            }
            cands = _ranked_candidates(
                team_id, role.key, iso_date, trainee_busy, declined_all, "trainee",
                ctx=ctx, learned=learned_cache.setdefault(role.key, learned_scores(team_id, role.key, iso_date)),
            )
            chosen = cands[0][0]["id"] if cands else None
            if not chosen:
                continue
            for tkey in list(trainee_work):
                t_entry = trainee_work[tkey]
                if t_entry["person_id"] == chosen and not t_entry["reserved"]:
                    del trainee_work[tkey]
            entry["person_id"] = chosen
            entry["status"] = "pending"

    desired = list(desired_by_key.values()) + list(trainee_work.values())
    missing = [
        role.key for role in roles
        if not role.combine and any(
            (desired_by_key.get((role.key, "responsible", slot)) or {}).get("person_id") is None
            for slot in range(role.slots)
        )
    ]
    db.sync_draft_assignments(schedule_id, desired)
    return missing




def open_slots(schedule_id: int, role: str) -> list[int]:
    sched = db.get_schedule_by_id(schedule_id)
    if not sched:
        return []
    role_obj = db.role_by_key(sched["team_id"], role)
    if not role_obj and not (sched["kind"] == "cleaning" and role == "cleaning"):
        return []
    slots = 2 if sched["kind"] == "cleaning" else role_obj.slots
    rows = {
        a["slot"]: a for a in db.assignments_of(schedule_id)
        if a["role"] == role and a["kind"] == "responsible"
    }
    return [
        slot for slot in range(slots)
        if slot not in rows
        or (rows[slot]["status"] != "confirmed" and not rows[slot]["reserved"])
    ]




def _mention(row, mentions: bool = False) -> str:
    name = str(row["name"] or "")
    if mentions and row["tg_id"]:
        return f'<a href="tg://user?id={row["tg_id"]}">{html.escape(name, quote=False)}</a>'
    if row["username"]:
        return f"{html.escape(name, quote=False) if mentions else name} @{row['username']}"
    return html.escape(name, quote=False) if mentions else name


def _who(a, mentions: bool = False) -> str:
    return _mention(a, mentions) if a["person_id"] else "⚠️ Нужен ответственный"


def _limit_post_lines(lines: list[str], mentions: bool) -> str:
    """Ограничить видимый текст Telegram, удаляя целые строки и никогда не разрывая HTML-теги."""
    result = []
    visible = 0
    for line in lines:
        plain = html.unescape(re.sub(r"<[^>]+>", "", line)) if mentions else line
        needed = len(plain) + (1 if result else 0)
        if visible + needed > 4048:
            result.append("…")
            break
        result.append(line)
        visible += needed
    return "\n".join(result).rstrip()


def render(schedule_id: int, draft: bool = False, mentions: bool = False) -> str:
    sched = db.get_schedule_by_id(schedule_id)
    rows = db.assignments_of(schedule_id)
    start = db.service_start_for(sched["team_id"], sched["date"])
    title = "🧹 УБОРКА" if sched["kind"] == "cleaning" else "ОСНОВНОЕ СЛУЖЕНИЕ"
    header = f"{title} · {human_date(sched['date'])}"
    if start:
        header += f" · {start}"
    if sched["kind"] == "cleaning":
        header += " · после служения"
    lines = [header, ""]

    if sched["kind"] == "cleaning":
        for row in sorted(rows, key=lambda r: r["slot"]):
            if row["status"] == "declined":
                continue
            lines.append(f"• {_who(row, mentions)}{_status_mark(row)}")
    else:
        by_role: dict = {}
        for row in rows:
            by_role.setdefault(row["role"], []).append(row)
        for role in db.roles_for_team(sched["team_id"]):
            role_title = html.escape(role.title, quote=False) if mentions else role.title
            role_plural = html.escape(role.plural, quote=False) if mentions else role.plural
            items = sorted(
                by_role.get(role.key, []), key=lambda r: (r["kind"] != "responsible", r["slot"])
            )
            leads = [a for a in items if a["kind"] == "responsible" and a["status"] != "declined"]
            trainees = [a for a in items if a["kind"] == "trainee" and a["person_id"]]
            if not leads and not trainees:
                continue
            if len(leads) == 1 and role.slots == 1:
                a = leads[0]
                lines.append(f"{role.emoji} {role_title} • {_who(a, mentions)}{_status_mark(a)}")
            else:
                lines.append(f"{role.emoji} {role_plural}:")
                for a in leads:
                    lines.append(f"  • {_who(a, mentions)}{_status_mark(a)}")
            for a in trainees:
                lines.append(f"  ↳ 🌱 {_who(a, mentions)}{_status_mark(a)}")
            lines.append("")

    if sched["description"]:
        lines.extend(["", html.escape(sched["description"], quote=False) if mentions else sched["description"]])
    return _limit_post_lines(lines, mentions)


def _status_mark(a, draft: bool = True) -> str:
    if a["status"] == "vacant":
        return ""
    return (" 🔒" if a["reserved"] else "") + {
        "confirmed": " ✅",
        "pending": " ⏳",
        "declined": " ❌",
    }.get(a["status"], "")


def promotion_hints(team_id: int) -> list:
    hints = []
    for role in db.roles_for_team(team_id):
        if role.combine:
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
    """Лист расписания: кто занят/свободен, отдых, серия подряд и нагрузка за месяц."""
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

    by_person: dict[int, list] = {}
    for a in rows:
        if a["person_id"] and a["status"] in {"pending", "confirmed"} and a["role"] in roles and not roles[a["role"]].combine:
            by_person.setdefault(a["person_id"], []).append(a)

    people = [p for p in db.all_people(team_id) if p["active"]]
    busy_count = sum(1 for p in people if p["id"] in by_person)
    free_count = sum(1 for p in people if p["id"] not in by_person and p["id"] not in declined_ids)
    dec_count = sum(1 for p in people if p["id"] in declined_ids and p["id"] not in by_person)

    lines = [
        f"📊 Лист расписания · {human_date(iso)} ({_WEEKDAY_NAMES[today_dt.weekday()]})",
        f"Занято основных ролей: {busy_count} чел. из {len(people)} · Свободны: {free_count} · Отказались: {dec_count}",
        "",
    ]
    ordered = sorted(
        people,
        key=lambda p: (
            0 if p["id"] in by_person else 1,
            -gaps.get(p["id"], 0),
            p["name"].lower(),
        ),
    )
    for p in ordered:
        pid = p["id"]
        name = esc(p["name"])
        m_list = by_person.get(pid, [])
        if m_list:
            parts = []
            for a in m_list:
                ro = roles.get(a["role"])
                title = ro.title if ro else a["role"]
                mark = "✅" if a["status"] == "confirmed" else "⏳"
                kind_note = "🌱" if a["kind"] == "trainee" else ""
                parts.append(f"{kind_note}{title} {mark}")
            lines.append(f"🔵 {name} — {', '.join(parts)}")
        elif pid in declined_ids:
            lines.append(f"⛔ {name} — отказался в этот день")
        else:
            lines.append(f"🟢 {name} — свободен, можно ставить")
        st = stats.get(pid)
        month_n = st["served_month"] if st else 0
        extra_n = st["clean_month"] if st else 0
        extra_part = f" · доп. ролей в мес.: {extra_n}" if extra_n else ""
        lines.append(
            f"   не участвовал {gaps.get(pid, 0)} {services_word(gaps.get(pid, 0))} · "
            f"подряд {streaks.get(pid, 0)} · в мес. {month_n}{extra_part}"
        )

    lines += [
        "",
        "🟢 можно ставить на свободную роль (стажёра можно повысить)",
        "«не участвовал» — сколько событий пропустил в основных ролях; «подряд» — сколько событий подряд участвует.",
    ]
    return "\n".join(lines)


