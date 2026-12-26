"""Клавиатуры бота без бизнес-логики. Минимум кнопок и вложенных экранов."""
from datetime import date as date_cls, timedelta
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db
from notifications import local_now

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_FULL = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]

KIND_CODES = {"responsible": "r", "trainee": "t", "clean": "c"}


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
        if r.key == db.CLEAN_ROLE_KEY:
            continue
        st = mastery_by_role.get(r.key)
        if st == "responsible":
            parts.append(r.emoji)
        elif st == "trainee":
            parts.append(f"{r.emoji}🌱")
    return " ".join(parts) or "без служений"


def label(row) -> str:
    nick = f" @{row['username']}" if row["username"] else ""
    return f"{row['name']}{nick}"


def roster(team_id: int, full: bool = True) -> InlineKeyboardMarkup:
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
    if full:
        rows.append([btn("➕ Добавить человека", "add"), btn("🔄 Подтянуть имена", "sync")])
    else:
        rows.append([btn("➕ Добавить человека", "add")])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_add() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", "add:cancel")]])


def delete_confirm(person_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"del:{person_id}:yes"), btn("Отмена", f"pp:{person_id}"),
    ]])


def person(person_id: int, team_id: int, roles: Optional[set] = None) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        if r.key == db.CLEAN_ROLE_KEY:
            continue
        if roles is not None and r.key not in roles:
            continue
        st = skill_state(person_id, r.key)
        mark = {"responsible": "✅ ответственный", "trainee": "🌱 стажёр", None: "—"}[st]
        rows.append([btn(f"{r.emoji} {r.title}: {mark}", f"sk:{person_id}:{r.key}")])
    if roles is None:
        p = db.get_person(person_id)
        rows.append([btn("✏️ Переименовать", f"rn:{person_id}")])
        rows.append([
            btn("🚫 Выключить" if p["active"] else "✅ Включить", f"tg:{person_id}"),
            btn("🗑 Удалить", f"del:{person_id}"),
        ])
    rows.append([back("list")])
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
    rows = [a for a in db.assignments_of(s["id"]) if a["kind"] != "clean"]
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


def scheduler_date_label(iso: str) -> str:
    import scheduler
    return scheduler.human_date(iso).lower()


def booking_dates_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for iso in upcoming_dates(team_id, count=8):
        d = date_cls.fromisoformat(iso)
        rows.append([btn(
            f"{scheduler_date_label(iso)} ({WEEKDAYS[d.weekday()].lower()}) · {_sched_mark(team_id, iso)}",
            f"br:{team_id}:{iso}",
        )])
    rows.append([back("sched")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_card(team_id: int, iso: str, full: bool = True) -> InlineKeyboardMarkup:
    s = db.get_schedule(team_id, iso)
    rows = []
    if not full:
        if s and s["status"] != "reserved":
            rows.append([btn("✏️ Изменить", f"ch:{iso}:{team_id}")])
        rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
        rows.append([back("sched")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if not s or s["status"] == "reserved":
        first_row = [btn("🎲 Собрать расписание", f"mk:{iso}:{team_id}")]
        if s:
            first_row.append(btn("🗑 Удалить", f"dl:{iso}:{team_id}"))
        rows.append(first_row)
        rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
        rows.append([back("sched")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    rows.append([
        btn("✏️ Изменить", f"ch:{iso}:{team_id}"),
        btn("🔄 Пересобрать", f"mk:{iso}:{team_id}"),
    ])
    rows.append([
        btn("📊 Лист", f"sh:{iso}:{team_id}"),
        btn("✏️ Описание", f"sd:{iso}:{team_id}"),
    ])
    open_rows = [a for a in db.assignments_of(s["id"]) if a["status"] in {"pending", "vacant"} and a["kind"] != "clean"]
    polls = [p for p in db.polls_of_schedule(s["id"]) if p["status"] == "pending"]
    if open_rows:
        remind_row = [btn("📨 Спросить всех", f"as:{iso}:{team_id}")]
        if polls or any(a["asked_at"] for a in open_rows if a["status"] == "pending"):
            remind_row.append(btn("🔔 Напомнить", f"rm:{iso}:{team_id}"))
        rows.append(remind_row)
    if s["status"] != "published":
        rows.append([btn("📤 Опубликовать", f"pb:{iso}:{team_id}")])
    rows.append([btn("🔒 Бронь на будущее", f"brm:{team_id}")])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sheet_markup(team_id: int, iso: str, schedule_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("✏️ Изменить слоты", f"ch:{iso}:{team_id}"), btn("🔄 Обновить", f"sh:{iso}:{team_id}")],
        [back(f"sc:{iso}:{team_id}")],
    ])


def schedule_delete_confirm(team_id: int, iso: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"dl:{iso}:{team_id}:yes"), btn("Отмена", f"sc:{iso}:{team_id}"),
    ]])


def slots_menu(team_id: int, iso: str, roles: Optional[set] = None) -> InlineKeyboardMarkup:
    s = db.get_schedule(team_id, iso)
    rows = []
    seen_roles = set()
    for a in db.assignments_of(s["id"]):
        if roles is not None and a["role"] not in roles:
            continue
        role = db.role_by_key(team_id, a["role"])
        title = role.title if role else a["role"]
        emoji = role.emoji if role else "•"
        who = a["name"] if a["person_id"] else "— пусто —"
        if a["kind"] == "clean":
            mark = "✅" if a["status"] == "confirmed" else "⏳"
            row = [btn(f"{emoji} Уборка {mark}: {who}", f"cs:{iso}:{a['role']}:c:{a['slot']}:{team_id}")]
        else:
            kind = " · стажёр" if a["kind"] == "trainee" else ""
            code = KIND_CODES[a["kind"]]
            row = [btn(f"{emoji} {title}{kind}: {who}", f"cs:{iso}:{a['role']}:{code}:{a['slot']}:{team_id}")]
            if a["kind"] == "responsible" and a["role"] not in seen_roles:
                seen_roles.add(a["role"])
                row.append(btn("➕ Стажёр", f"ta:{iso}:{a['role']}:{team_id}"))
        rows.append(row)
    rows.append([back(f"sc:{iso}:{team_id}")])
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
    current_assignment_id: Optional[int] = None,
) -> InlineKeyboardMarkup:
    code = KIND_CODES[kind]
    rows = []
    if current_assignment_id is not None:
        rows.append([btn("✅ Подтвердить текущего человека", f"cok:{current_assignment_id}:{team_id}")])
    for item in candidates:
        p = item[0] if isinstance(item, tuple) else item
        tag = item[1] if isinstance(item, tuple) else ""
        rows.append([btn(f"{label(p)}{tag}"[:64], f"cp:{iso}:{role_key}:{code}:{slot}:{p['id']}:{team_id}")])
    rows.append([btn("🕳 Оставить пустым", f"cp:{iso}:{role_key}:{code}:{slot}:0:{team_id}")])
    rows.append([back(f"ch:{iso}:{team_id}")])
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
    clean_role = db.role_by_key(team_id, db.CLEAN_ROLE_KEY)
    clean_slots = clean_role.slots if clean_role else 0
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn(f"📆 День служения: {days_text}", "a:days"), btn(f"⏳ За {db.get_int(team_id, 'lead_days')} дн.", "a:lead")],
        [btn(f"🕐 Публиковать за {db.get_int(team_id, 'publish_hours')} ч.", "a:hours")],
        [btn(f"🧹 Мест на уборке: {clean_slots}", "a:clean_slots")],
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
    rows.append([back("auto")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def choice_menu(key: str, values: list, current: int, suffix: str) -> InlineKeyboardMarkup:
    rows, line = [], []
    for v in values:
        line.append(btn(("✅ " if v == current else "") + f"{v} {suffix}", f"a:{key}:{v}"))
        if len(line) == 3:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    rows.append([back("auto")])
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
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_work_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📋 Расписание", "sched")],
        [btn("📊 Лист служения", f"sh_nearest:{team_id}")],
        [back(f"tm:{team_id}")],
    ])


def team_people_menu(team_id: int, is_superadmin: bool, full: bool = True) -> InlineKeyboardMarkup:
    """Расширенное меню команды — вынесено в настройки, чтобы не перегружать главный экран."""
    rows = [[btn("👥 Люди", "list")]]
    if full:
        rows.append([btn("🎯 Кураторы ролей", f"tm:{team_id}:rcur")])
    if is_superadmin:
        rows.append([btn("⚙️ Роли", f"tm:{team_id}:roles")])
        rows.append([btn("👤 Куратор команды", f"tm:{team_id}:curator")])
    rows.append([back(f"tm:{team_id}:cat:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_auto_menu(team_id: int) -> InlineKeyboardMarkup:
    return auto_menu(team_id)


def team_settings_menu(team_id: int, is_superadmin: bool) -> InlineKeyboardMarkup:
    rows = auto_menu(team_id).inline_keyboard[:-1]
    rows = list(rows)
    rows.append([btn("⏱ Начало служения", f"tm:{team_id}:service_time"), btn("🔗 Группа", f"tm:{team_id}:group")])
    rows.append([btn("👥 Роли и кураторы", f"tm:{team_id}:team_admin")])
    if is_superadmin:
        rows.append([btn("🗑 Удалить команду", f"tm:{team_id}:del")])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_curators_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        n = len(db.role_curators(team_id, r.key))
        mark = f"👤 {n}" if n else "—"
        rows.append([btn(f"{r.emoji} {r.title} · {mark}", f"tm:{team_id}:rcur_role:{r.key}")])
    rows.append([back(f"tm:{team_id}:team_admin")])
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
    rows.append([back("auto")])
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
        if r.key == db.CLEAN_ROLE_KEY:
            rows.append([
                btn(f"{r.emoji} {r.title} (цель: {r.slots})", f"tm:{team_id}:role_edit:{r.key}"),
                btn("🗑", f"tm:{team_id}:role_del:{r.key}"),
            ])
            continue
        combine = "🤝 Совмещать" if r.combine else "🚫 Не совмещать"
        rows.append([
            btn(f"{r.emoji} {r.title} ({r.slots})", f"tm:{team_id}:role_edit:{r.key}"),
            btn(combine, f"tm:{team_id}:role_combine:{r.key}"),
            btn("🗑", f"tm:{team_id}:role_del:{r.key}"),
        ])
    rows.append([btn("➕ Добавить роль", f"tm:{team_id}:role_add")])
    rows.append([back(f"tm:{team_id}:team_admin")])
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
        if role.key == db.CLEAN_ROLE_KEY:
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
