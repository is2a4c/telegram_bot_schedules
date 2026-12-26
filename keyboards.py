"""Клавиатуры бота без бизнес-логики. Минимум кнопок и вложенных экранов."""
from datetime import date as date_cls, timedelta
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db
import scheduler
from notifications import local_now

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_FULL = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]

KIND_CODES = {"responsible": "r", "trainee": "t"}


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def ask_keyboard(assignment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("✅ Смогу", f"ans:{assignment_id}:yes"),
        btn("❌ Не смогу", f"ans:{assignment_id}:no"),
    ]])


def back(data: str = "menu") -> InlineKeyboardButton:
    return btn("⬅️ Назад", data)


def learned_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Забыть всё выученное", "learn:forget")],
        [back(f"tm:{team_id}:cat:settings")],
    ])


def forget_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("Да, забыть", "learn:forget:yes"), btn("Отмена", "learn")],
    ])


# ---------- люди ----------

def skill_state(person_id: int, role_key: str):
    for s in db.skills_of(person_id):
        if s["role"] == role_key:
            return s["mastery"]
    return None


def skills_short(person_id: int, team_id: int) -> str:
    mastery = {s["role"]: s["mastery"] for s in db.skills_of(person_id)}
    return _skills_label(db.roles_for_team(team_id), mastery)


def _skills_label(roles: list, mastery_by_role: dict) -> str:
    parts = []
    for r in roles:
        if r.combine:
            continue
        st = mastery_by_role.get(r.key)
        if st == "responsible":
            parts.append(r.emoji)
        elif st == "trainee":
            parts.append(f"{r.emoji}🌱")
    return " ".join(parts) or "без ролей"


def label(row) -> str:
    nick = f" @{row['username']}" if row["username"] else ""
    return f"{row['name']}{nick}"


def roster(team_id: int, full: bool = True, is_superadmin: bool = False) -> InlineKeyboardMarkup:
    rows = []
    roles = db.roles_for_team(team_id)
    skills = db.skills_by_person(team_id)
    gaps = db.service_gaps(team_id, local_now().date().isoformat())
    for p in db.all_people(team_id):
        mark = "" if p["active"] else "🚫 "
        mastery = {role_key: level for role_key, level in skills.get(p["id"], ())}
        short = _skills_label(roles, mastery)
        gap = gaps.get(p["id"], 0)
        rest = f" · ⏳ {gap}" if gap else ""
        rows.append([btn(f"{mark}{label(p)} · {short}{rest}", f"pp:{p['id']}")])
    rows.append([btn("➕ Добавить человека", "add")])
    if full:
        manage_row = [btn("🎯 Кураторы ролей", f"tm:{team_id}:rcur")]
        if is_superadmin:
            manage_row.append(btn("⚙️ Роли", f"tm:{team_id}:roles"))
        rows.append(manage_row)
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_add() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", "add:cancel")]])


def delete_confirm(person_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"del:{person_id}:yes"), btn("Отмена", f"pp:{person_id}"),
    ]])


def person(
    person_id: int, team_id: int, roles: Optional[set] = None,
    can_manage_team: bool = False, is_superadmin: bool = False,
) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        if r.combine:
            continue
        if roles is not None and r.key not in roles:
            continue
        st = skill_state(person_id, r.key)
        mark = {"responsible": "✅ ответственный", "trainee": "🌱 стажёр", None: "—"}[st]
        rows.append([btn(f"{r.emoji} {r.title}: {mark}", f"sk:{person_id}:{r.key}")])
    p = db.get_person(person_id)
    if roles is None and p:
        rows.append([btn("✏️ Переименовать", f"rn:{person_id}")])
        rows.append([
            btn("🚫 Выключить" if p["active"] else "✅ Включить", f"tg:{person_id}"),
            btn("🗑 Удалить", f"del:{person_id}"),
        ])
    if p and p["tg_id"]:
        if is_superadmin:
            team = db.get_team(team_id)
            is_cur = bool(team and team["curator_tg_id"] == p["tg_id"])
            rows.append([btn(
                "✖ Снять куратора команды" if is_cur else "👤 Сделать куратором команды",
                f"pc:t:{team_id}:{person_id}",
            )])
        if can_manage_team:
            rows.append([btn("🎯 Кураторские роли", f"pc:r:{team_id}:{person_id}")])
    rows.append([back(f"tm:{team_id}:cat:team")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def person_role_curators(team_id: int, person_id: int, curated: set) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        if r.combine:
            continue
        mark = "✅ " if r.key in curated else ""
        rows.append([btn(f"{mark}{r.emoji} {r.title}", f"pc:rt:{team_id}:{person_id}:{r.key}")])
    rows.append([back(f"pp:{person_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- расписания ----------

def upcoming_dates(team_id: int, count: int = 6, include_today: bool = True) -> list:
    """Ближайшие даты служений по выбранным дням недели (в локальном часовом поясе)."""
    days = db.service_days(team_id) or [6]
    today = local_now().date()
    out = []
    for shift in range(0, 90):
        d = today + timedelta(days=shift)
        if include_today or shift > 0:
            if d.weekday() in days:
                out.append(d.isoformat())
                if len(out) >= count:
                    break
    return out


def _sched_mark(team_id: int, iso: str) -> str:
    s = db.get_schedule(team_id, iso)
    if not s:
        return "не собрано"
    combine_keys = {r.key for r in db.roles_for_team(team_id) if r.combine}
    rows = [
        a for a in db.assignments_of(s["id"])
        if a["role"] not in combine_keys and (a["kind"] == "responsible" or a["person_id"])
    ]
    if s["status"] == "published":
        return "в посте ✅"
    if s["status"] == "reserved":
        return "есть бронь 🔒"
    if s["status"] == "ready":
        return "готово к публикации"
    ok = sum(1 for r in rows if r["status"] == "confirmed")
    total = sum(1 for r in rows if r["person_id"])
    gap = sum(1 for r in rows if r["status"] == "vacant")
    return f"ответили {ok}/{total}" + (f", пусто: {gap}" if gap else "")




def schedules_menu(team_id: int) -> InlineKeyboardMarkup:
    """Компактный список будущих служений — для брони и перехода на нужную дату."""
    rows = []
    for iso in upcoming_dates(team_id, count=8):
        d = date_cls.fromisoformat(iso)
        rows.append([btn(
            f"{scheduler_date_label(iso)}, {WEEKDAYS[d.weekday()].lower()} · {_sched_mark(team_id, iso)}",
            f"sc:{iso}:{team_id}",
        )])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    tomorrow = (local_now().date() + timedelta(days=1)).isoformat()
    for sched in db.recent_schedules(team_id, 12, tomorrow):
        if not scheduler.service_started(team_id, sched["date"]):
            continue
        title = "🧹 Уборка" if sched["kind"] == "cleaning" else "📅 Основное"
        suffix = _kind_suffix(sched["kind"])
        rows.append([btn(
            f"{scheduler.human_date(sched['date'])} · {title}",
            f"sc:{sched['date']}:{team_id}{suffix}",
        )])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def scheduler_date_label(iso: str) -> str:
    return scheduler.human_date(iso).lower()


def booking_dates_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for iso in upcoming_dates(team_id, count=8):
        d = date_cls.fromisoformat(iso)
        rows.append([btn(
            f"{scheduler_date_label(iso)} ({WEEKDAYS[d.weekday()].lower()}) · {_sched_mark(team_id, iso)}",
            f"br:{team_id}:{iso}",
        )])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _norm_service_kind(service_kind: str) -> str:
    return "cleaning" if service_kind == "cleaning" else "main"


def _kind_suffix(service_kind: str) -> str:
    return ":cleaning" if _norm_service_kind(service_kind) == "cleaning" else ""


def schedule_card(
    team_id: int, iso: str, full: bool = True, service_kind: str = "main",
    roles: Optional[set] = None,
) -> InlineKeyboardMarkup:
    service_kind = _norm_service_kind(service_kind)
    suffix = _kind_suffix(service_kind)
    s = db.get_schedule(team_id, iso, service_kind)
    switch_row = [
        btn("📅 Основное", f"sc:{iso}:{team_id}:main"),
        btn("🧹 Уборка", f"sc:{iso}:{team_id}:cleaning"),
    ]
    back_row = [back(f"tm:{team_id}")]
    rows = [switch_row]

    if s and scheduler.service_started(team_id, iso):
        if service_kind == "cleaning":
            rows.append([btn("📋 Итоги уборки", f"atb:{s['id']}:cleaning")])
        else:
            for role in db.roles_for_team(team_id):
                if roles is None or role.key in roles:
                    rows.append([btn(f"📋 Итоги · {role.title}", f"atb:{s['id']}:{role.key}")])
        rows.append(back_row)
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if not full:
        if service_kind == "main":
            if s and s["status"] != "reserved":
                rows.append([btn("✏️ Изменить", f"ch:{iso}:{team_id}{suffix}")])
            rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
        rows.append(back_row)
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if not s or s["status"] == "reserved":
        first_row = [btn("🎲 Собрать расписание", f"mk:{iso}:{team_id}{suffix}")]
        if s:
            first_row.append(btn("🗑 Удалить", f"dl:{iso}:{team_id}{suffix}"))
        rows.append(first_row)
        if s:
            rows.append([btn("✏️ Изменить", f"ch:{iso}:{team_id}{suffix}")])
        if service_kind == "main":
            rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
        rows.append(back_row)
        return InlineKeyboardMarkup(inline_keyboard=rows)

    rows.append([
        btn("✏️ Изменить", f"ch:{iso}:{team_id}{suffix}"),
        btn("🔄 Пересобрать", f"mk:{iso}:{team_id}{suffix}"),
    ])
    if service_kind == "cleaning":
        rows.append([btn("✏️ Описание", f"sd:{iso}:{team_id}:cleaning")])
        open_rows = [
            a for a in db.assignments_of(s["id"])
            if a["role"] == "cleaning" and a["kind"] == "responsible" and a["slot"] in (0, 1)
            and a["status"] in {"pending", "vacant"}
        ]
    else:
        rows.append([
            btn("📊 Лист", f"sh:{iso}:{team_id}"),
            btn("✏️ Описание", f"sd:{iso}:{team_id}"),
        ])
        combine_keys = {r.key for r in db.roles_for_team(team_id) if r.combine}
        open_rows = [
            a for a in db.assignments_of(s["id"])
            if a["status"] in {"pending", "vacant"} and a["role"] not in combine_keys
        ]
    polls = [p for p in db.polls_of_schedule(s["id"]) if p["status"] == "pending"]
    if open_rows:
        remind_row = [btn("📨 Спросить всех", f"as:{iso}:{team_id}{suffix}")]
        if polls or any(a["asked_at"] for a in open_rows if a["status"] == "pending"):
            remind_row.append(btn("🔔 Напомнить", f"rm:{iso}:{team_id}{suffix}"))
        rows.append(remind_row)
    if s["status"] != "published":
        rows.append([btn("📤 Опубликовать", f"pb:{iso}:{team_id}{suffix}")])
    if service_kind == "main":
        rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
    rows.append(back_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sheet_markup(
    team_id: int, iso: str, schedule_id: int, service_kind: str = "main"
) -> InlineKeyboardMarkup:
    sched = db.get_schedule_by_id(schedule_id)
    if sched is not None and "kind" in sched.keys():
        service_kind = sched["kind"]
    suffix = _kind_suffix(service_kind)
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("✏️ Изменить слоты", f"ch:{iso}:{team_id}{suffix}"), btn("🔄 Обновить", f"sh:{iso}:{team_id}{suffix}")],
        [back(f"sc:{iso}:{team_id}{suffix}")],
    ])


def schedule_delete_confirm(
    team_id: int, iso: str, service_kind: str = "main"
) -> InlineKeyboardMarkup:
    suffix = _kind_suffix(service_kind)
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"dl:{iso}:{team_id}:yes{suffix}"), btn("Отмена", f"sc:{iso}:{team_id}{suffix}"),
    ]])


def slots_menu(
    team_id: int, iso: str, roles: Optional[set] = None, service_kind: str = "main"
) -> InlineKeyboardMarkup:
    service_kind = _norm_service_kind(service_kind)
    suffix = _kind_suffix(service_kind)
    s = db.get_schedule(team_id, iso, service_kind)
    assignments = db.assignments_of(s["id"]) if s else []
    by_slot = {(a["role"], a["kind"], a["slot"]): a for a in assignments}
    rows = []

    if service_kind == "cleaning":
        last_slot = max((a["slot"] for a in assignments if a["role"] == "cleaning"), default=1)
        for slot in range(max(2, last_slot + 1)):
            a = by_slot.get(("cleaning", "responsible", slot))
            who = a["name"] if a and a["person_id"] else "— пусто —"
            rows.append([btn(f"🧹 Уборка {slot + 1}: {who}", f"cs:{iso}:cleaning:r:{slot}:{team_id}:cleaning")])
        rows.append([back(f"sc:{iso}:{team_id}:cleaning")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    for role in db.roles_for_team(team_id):
        if role.combine or (roles is not None and role.key not in roles):
            continue
        for slot in range(role.slots):
            a = by_slot.get((role.key, "responsible", slot))
            who = a["name"] if a and a["person_id"] else "— пусто —"
            row = [btn(f"{role.emoji} {role.title}: {who}", f"cs:{iso}:{role.key}:r:{slot}:{team_id}")]
            if slot == 0:
                row.append(btn("➕ Стажёр", f"ta:{iso}:{role.key}:{team_id}"))
            rows.append(row)
        trainees = sorted(
            (a for a in assignments if a["role"] == role.key and a["kind"] == "trainee" and a["person_id"]),
            key=lambda a: a["slot"],
        )
        for a in trainees:
            rows.append([btn(
                f"{role.emoji} {role.title} · стажёр: {a['name']}",
                f"cs:{iso}:{role.key}:t:{a['slot']}:{team_id}",
            )])
    rows.append([back(f"sc:{iso}:{team_id}{suffix}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)




def trainee_candidates_menu(
    iso: str, role_key: str, candidates: list, team_id: int
) -> InlineKeyboardMarkup:
    rows = []
    for item in candidates:
        p = item[0] if isinstance(item, tuple) else item
        tag = item[1] if isinstance(item, tuple) else ""
        rows.append([btn(f"{label(p)}{tag}"[:60], f"tp:{iso}:{role_key}:{p['id']}:{team_id}")])
    rows.append([back(f"ch:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def offer_candidates(
    assignment_id: int, role_key: str, kind: str, candidates: list, iso: str, team_id: int
) -> InlineKeyboardMarkup:
    rows = [[btn(label(p), f"of:{assignment_id}:{p['id']}")] for p in candidates[:25]]
    rows.append([back(f"sc:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def candidates_menu(
    iso: str, role_key: str, kind: str, slot: int, candidates: list, team_id: int,
    current_assignment_id: Optional[int] = None, service_kind: str = "main",
) -> InlineKeyboardMarkup:
    code = KIND_CODES[kind]
    suffix = _kind_suffix(service_kind)
    current = db.get_assignment(current_assignment_id) if current_assignment_id is not None else None
    cur_pid = current["person_id"] if current else None
    rows = []
    if current and current["status"] == "pending" and cur_pid:
        rows.append([btn(f"✅ Подтвердить {current['name']}"[:64], f"cok:{current['id']}:{team_id}")])
    seen = set()
    for item in candidates:
        p = item[0] if isinstance(item, tuple) else item
        tag = item[1] if isinstance(item, tuple) else ""
        if p["id"] == cur_pid or p["id"] in seen:
            continue
        seen.add(p["id"])
        rows.append([btn(f"{label(p)}{tag}"[:64], f"cp:{iso}:{role_key}:{code}:{slot}:{p['id']}:{team_id}{suffix}")])
    if cur_pid:
        rows.append([btn("🚫 Снять человека", f"cp:{iso}:{role_key}:{code}:{slot}:0:{team_id}{suffix}")])
    rows.append([back(f"ch:{iso}:{team_id}{suffix}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- настройки и автопилот (автопилот всегда включён) ----------

def auto_menu(team_id: int) -> InlineKeyboardMarkup:
    days = db.service_days(team_id)
    days_text = ", ".join(WEEKDAYS[d] for d in days) if days else "Вс"
    chat = (
        db.get_setting(team_id, "publish_chat_title")
        or db.get_setting(team_id, "publish_chat")
        or "не задан"
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn(f"📆 День события: {days_text}", "a:days"), btn(f"⏳ За {db.get_int(team_id, 'lead_days')} дн.", "a:lead")],
        [btn(f"📢 Чат: {chat}", "a:chat")],
        [back(f"tm:{team_id}:cat:settings")],
    ])




def days_menu(team_id: int) -> InlineKeyboardMarkup:
    chosen = set(db.service_days(team_id))
    rows, line = [], []
    for i, name in enumerate(WEEKDAYS):
        line.append(btn(("✅ " if i in chosen else "") + name, f"a:day:{i}"))
        if len(line) == 4:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    rows.append([back(f"tm:{team_id}:cat:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def choice_menu(
    key: str, values: list, current: int, suffix: str, team_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    rows, line = [], []
    for v in values:
        line.append(btn(("✅ " if v == current else "") + f"{v} {suffix}", f"a:{key}:{v}"))
        if len(line) == 3:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    rows.append([back(f"tm:{team_id}:cat:settings" if team_id is not None else "menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def open_schedule(team_id: int, iso: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("👀 Открыть расписание", f"sc:{iso}:{team_id}"),
    ]])


def publish_prompt(team_id: int, iso: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("📤 Опубликовать", f"pb:{iso}:{team_id}"),
        btn("👀 Посмотреть", f"sc:{iso}:{team_id}"),
    ]])


# ---------- команды ----------

def teams_menu(teams: list, is_superadmin: bool, can_publish: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for t in teams:
        mark = "👤" if t["curator_tg_id"] else "—"
        group = "📎" if t["group_chat_id"] else "🔗"
        rows.append([btn(f"{group} {t['name']} · куратор {mark}", f"tm:{t['id']}")])
    if can_publish:
        rows.append([btn("📢 Публикации", "pub")])
    if is_superadmin:
        rows.append([btn("➕ Создать команду", "team_add")])
    if teams or is_superadmin or can_publish:
        rows.append([btn("❓ Как это работает", "howto")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def publications_menu(can_manage_editors: bool) -> InlineKeyboardMarkup:
    rows = [[btn("📢 Пост в каналы", "maxpost")]]
    if can_manage_editors:
        rows.append([btn("✍️ Редакторы", "editors")])
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def editors_menu(editors: list) -> InlineKeyboardMarkup:
    rows = []
    for e in editors:
        nick = f" @{e['username']}" if e["username"] else ""
        rows.append([btn(f"✖ {e['name'] or 'id'} {nick}".strip(), f"ed:del:{e['tg_id']}")])
    rows.append([btn("➕ Добавить редактора", "ed:add")])
    rows.append([back("pub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def maxpost_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", "mx:cancel")]])


def maxpost_draft(has_links: bool) -> InlineKeyboardMarkup:
    rows = []
    if has_links:
        rows.append([btn("✅ Опубликовать", "mx:go")])
    rows.append([btn("🗑 Очистить", "mx:reset"), btn("Отмена", "mx:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_card(team_id: int, full: bool = True) -> InlineKeyboardMarkup:
    """Главный экран команды: только расписание, команда и настройки."""
    rows = [[btn("📅 Расписание", "sched")], [btn("👥 Команда", f"tm:{team_id}:cat:team")]]
    if full:
        rows.append([btn("⚙️ Настройки", f"tm:{team_id}:cat:settings")])
    if any(
        scheduler.service_started(team_id, s["date"])
        for s in db.recent_schedules(
            team_id, 20, (local_now().date() + timedelta(days=1)).isoformat()
        )
    ):
        rows.append([btn("📋 Итоги", "history")])
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_settings_menu(team_id: int, is_superadmin: bool) -> InlineKeyboardMarkup:
    rows = list(auto_menu(team_id).inline_keyboard[:-1])
    rows.append([btn("⏱ Начало", f"tm:{team_id}:service_time")])
    if is_superadmin:
        rows.append([btn("🗑 Удалить команду", f"tm:{team_id}:del")])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_curators_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        if r.combine:
            continue
        n = len(db.role_curators(team_id, r.key))
        mark = f"👤 {n}" if n else "—"
        rows.append([btn(f"{r.emoji} {r.title} · {mark}", f"tm:{team_id}:rcur_role:{r.key}")])
    rows.append([back(f"tm:{team_id}:cat:team")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_curators_of(team_id: int, key: str, curators: list) -> InlineKeyboardMarkup:
    rows = [
        [btn(f"✖ {name}", f"tm:{team_id}:rcur_del:{key}:{tg_id}")]
        for tg_id, name in curators
    ]
    rows.append([btn("➕ Добавить куратора роли", f"tm:{team_id}:rcur_add:{key}")])
    rows.append([back(f"tm:{team_id}:rcur")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_time_menu(team_id: int, times: dict, service_days: list) -> InlineKeyboardMarkup:
    rows = []
    shown_days = set(service_days)
    for weekday in range(7):
        value = times.get(weekday)
        mark = "•" if weekday in shown_days else " "
        rows.append([btn(
            f"{mark} {WEEKDAYS[weekday]} · {value or '—'}",
            f"tm:{team_id}:service_time:{weekday}",
        )])
    if times:
        rows.append([btn("🗑 Убрать все дни", f"tm:{team_id}:service_time_clear")])
    rows.append([back(f"tm:{team_id}:cat:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_time_clear_confirm(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, убрать", f"tm:{team_id}:service_time_clear:yes"),
        btn("Отмена", f"tm:{team_id}:service_time"),
    ]])


def team_delete_confirm(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"tm:{team_id}:del:yes"), btn("Отмена", f"tm:{team_id}"),
    ]])


def roles_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        rows.append([
            btn(f"{r.emoji} {r.title} ({r.slots})", f"tm:{team_id}:role_edit:{r.key}"),
            btn("🗑", f"tm:{team_id}:role_del:{r.key}"),
        ])
    rows.append([btn("➕ Добавить роль", f"tm:{team_id}:role_add")])
    rows.append([back(f"tm:{team_id}:cat:team")])
    return InlineKeyboardMarkup(inline_keyboard=rows)




def role_form_cancel(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", f"tm:{team_id}:roles")]])


def cancel_to(data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", data)]])


def role_delete_confirm(team_id: int, key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"tm:{team_id}:role_del:{key}:yes"),
        btn("Отмена", f"tm:{team_id}:roles"),
    ]])


def curator_form_cancel(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", f"tm:{team_id}")]])


def reservation_slots(team_id: int, iso: str, roles: Optional[set] = None) -> InlineKeyboardMarkup:
    s = db.get_schedule(team_id, iso)
    assigned = {
        (a["role"], a["slot"]): a for a in db.assignments_of(s["id"])
        if a["kind"] == "responsible"
    } if s else {}
    rows = []
    for role in db.roles_for_team(team_id):
        if role.combine:
            continue
        if roles is not None and role.key not in roles:
            continue
        for slot in range(role.slots):
            a = assigned.get((role.key, slot))
            who = a["name"] if a and a["person_id"] else "свободно"
            mark = "🔒 " if a and a["reserved"] else ""
            row = [btn(f"{mark}{role.emoji} {role.title} {slot + 1}: {who}",
                       f"bs:{team_id}:{iso}:{role.key}:{slot}")]
            if slot == 0:
                row.append(btn("➕ Стажёр", f"ta:{iso}:{role.key}:{team_id}"))
            rows.append(row)
    rows.append([back(f"sc:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)




def reservation_candidates(team_id: int, iso: str, role: str, slot: int, candidates: list) -> InlineKeyboardMarkup:
    rows = []
    for item in candidates:
        p = item[0] if isinstance(item, tuple) else item
        rows.append([btn(label(p), f"bp:{team_id}:{iso}:{role}:{slot}:{p['id']}")])
    rows.append([btn("🔓 Снять бронь", f"bp:{team_id}:{iso}:{role}:{slot}:0")])
    rows.append([back(f"br:{team_id}:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
