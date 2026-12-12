"""Все клавиатуры бота. Логики здесь нет — только то, что видит пользователь."""
from datetime import date as date_cls, timedelta
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db
from notifications import local_now

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_FULL = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]


KIND_CODES = {"responsible": "r", "trainee": "t"}


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def ask_keyboard(assignment_id: int, has_checklists: bool = False) -> InlineKeyboardMarkup:
    rows = [[
        btn("✅ Смогу", f"ans:{assignment_id}:yes"),
        btn("❌ Не смогу", f"ans:{assignment_id}:no"),
    ]]
    if has_checklists:
        rows.append([btn("📋 Чек-лист", f"clr:{assignment_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back(data: str = "menu") -> InlineKeyboardButton:
    return btn("⬅️ Назад", data)


def learned_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Забыть всё выученное", "learn:forget")],
        [back(f"tm:{team_id}:cat:auto")],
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
    """full=False — вид для куратора роли: без общих для команды действий."""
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
    rows.append([back(f"tm:{team_id}:cat:team")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_add() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", "add:cancel")]])


def delete_confirm(person_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"del:{person_id}:yes"), btn("Отмена", f"pp:{person_id}"),
    ]])


def person(person_id: int, team_id: int, roles: Optional[set] = None) -> InlineKeyboardMarkup:
    """roles — ключи ролей, которыми можно управлять (куратор роли);
    None — вся команда, вместе с переименованием/выключением/удалением."""
    rows = []
    for r in db.roles_for_team(team_id):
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

def upcoming_dates(team_id: int, count: int = 6) -> list:
    """Ближайшие даты служений по выбранным дням недели."""
    days = db.service_days(team_id) or [6]
    today = date_cls.today()
    out = []
    for shift in range(0, 90):
        d = today + timedelta(days=shift)
        if d.weekday() in days:
            out.append(d.isoformat())
            if len(out) >= count:
                break
    return out


def _sched_mark(team_id: int, iso: str) -> str:
    s = db.get_schedule(team_id, iso)
    if not s:
        return "—"
    rows = db.assignments_of(s["id"])
    if s["status"] == "published":
        return "опубликовано ✅"
    if s["status"] == "reserved":
        return "есть бронь 🔒"
    if s["status"] == "ready":
        return "готово к публикации"
    total = len(rows)
    ok = sum(1 for r in rows if r["status"] == "confirmed")
    gap = sum(1 for r in rows if r["status"] == "vacant")
    if s["status"] == "draft":
        return "черновик" + (f", дыр: {gap}" if gap else "")
    return f"ответили {ok}/{total}" + (f", дыр: {gap}" if gap else "")


def schedules_menu(team_id: int) -> InlineKeyboardMarkup:
    import scheduler
    rows = []
    for iso in upcoming_dates(team_id):
        d = date_cls.fromisoformat(iso)
        rows.append([btn(
            f"{scheduler.human_date(iso).lower()}, {WEEKDAYS[d.weekday()].lower()} · "
            f"{_sched_mark(team_id, iso)}",
            f"sc:{iso}:{team_id}",
        )])
    rows.append([back(f"tm:{team_id}:cat:work")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_card(team_id: int, iso: str, full: bool = True) -> InlineKeyboardMarkup:
    """full=False — куратор роли: только замена в своих слотах."""
    s = db.get_schedule(team_id, iso)
    rows = []
    if not full:
        if s and s["status"] != "reserved":
            rows.append([btn("✏️ Заменить", f"ch:{iso}:{team_id}")])
    elif not s or s["status"] == "reserved":
        rows.append([btn("🎲 Собрать расписание", f"mk:{iso}:{team_id}")])
        if s:
            rows.append([btn("🗑 Удалить", f"dl:{iso}:{team_id}")])
    else:
        rows.append([
            btn("🔄 Пересобрать", f"mk:{iso}:{team_id}"),
            btn("✏️ Заменить", f"ch:{iso}:{team_id}"),
        ])
        open_rows = [a for a in db.assignments_of(s["id"]) if a["status"] != "confirmed"]
        polls = [p for p in db.polls_of_schedule(s["id"]) if p["status"] == "pending"]
        if open_rows:
            rows.append([btn("📨 Спросить всех", f"as:{iso}:{team_id}")])
        if polls or any(a["asked_at"] for a in open_rows if a["status"] == "pending"):
            rows.append([btn("🔔 Напомнить молчунам", f"rm:{iso}:{team_id}")])
        rows.append([btn("📤 Опубликовать", f"pb:{iso}:{team_id}")])
        rows.append([btn("✏️ Описание", f"sd:{iso}:{team_id}")])
        rows.append([btn("🗑 Удалить", f"dl:{iso}:{team_id}")])
    rows.append([btn("🔒 Забронировать место", f"br:{team_id}:{iso}")])
    rows.append([back("sched")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_delete_confirm(team_id: int, iso: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"dl:{iso}:{team_id}:yes"), btn("Отмена", f"sc:{iso}:{team_id}"),
    ]])


def slots_menu(team_id: int, iso: str, roles: Optional[set] = None) -> InlineKeyboardMarkup:
    """Выбор места в расписании, которое нужно переиграть. roles — только
    слоты этих ролей (куратор роли); None — все."""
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
        kind = " · стажёр" if a["kind"] == "trainee" else ""
        code = KIND_CODES[a["kind"]]
        row = [btn(f"{emoji} {title}{kind}: {who}", f"cs:{iso}:{a['role']}:{code}:{a['slot']}:{team_id}")]
        if a["kind"] == "responsible" and a["role"] not in seen_roles:
            seen_roles.add(a["role"])
            row.append(btn("➕ Стажёр", f"ta:{iso}:{a['role']}:{team_id}"))
        rows.append(row)
    rows.append([back(f"ch:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def trainee_candidates_menu(
    iso: str, role_key: str, candidates: list, team_id: int
) -> InlineKeyboardMarkup:
    rows = [[btn(label(p), f"tp:{iso}:{role_key}:{p['id']}:{team_id}")] for p in candidates]
    rows.append([back(f"ch:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def offer_candidates(
    assignment_id: int, role_key: str, kind: str, candidates: list, iso: str, team_id: int
) -> InlineKeyboardMarkup:
    rows = [[btn(label(p), f"of:{assignment_id}:{p['id']}")] for p in candidates]
    rows.append([back(f"sc:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def candidates_menu(
    iso: str, role_key: str, kind: str, slot: int, candidates: list, team_id: int
) -> InlineKeyboardMarkup:
    code = KIND_CODES[kind]
    rows = []
    for p in candidates:
        rows.append([btn(label(p), f"cp:{iso}:{role_key}:{code}:{slot}:{p['id']}:{team_id}")])
    rows.append([btn("🕳 Оставить пустым", f"cp:{iso}:{role_key}:{code}:{slot}:0:{team_id}")])
    rows.append([back(f"ch:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- автопилот ----------

def auto_menu(team_id: int) -> InlineKeyboardMarkup:
    on = db.get_flag(team_id, "auto_enabled")
    days = db.service_days(team_id)
    days_text = ", ".join(WEEKDAYS[d] for d in days) if days else "не выбраны"
    chat = (
        db.get_setting(team_id, "publish_chat_title")
        or db.get_setting(team_id, "publish_chat")
        or "не задан"
    )
    thread = db.get_setting(team_id, "publish_thread_title")
    if thread:
        chat = f"{chat} → {thread}"
    pub = "сам публикую" if db.get_flag(team_id, "auto_publish") else "спрошу тебя"
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🤖 Автопилот: ВКЛ ✅" if on else "🤖 Автопилот: выкл", "a:toggle")],
        [btn(f"📆 Дни служений: {days_text}", "a:days")],
        [btn(f"⏳ Собирать за {db.get_int(team_id, 'lead_days')} дн.", "a:lead")],
        [btn(f"📤 Публикация: {pub}", "a:pub")],
        [btn(
            f"🕐 Публиковать за {db.get_int(team_id, 'publish_hours')} ч. до начала",
            "a:hours",
        )],
        [btn(f"📢 Чат: {chat}", "a:chat")],
        [back(f"tm:{team_id}:cat:auto")],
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


# Кнопки уведомлений несут team_id: к нажатию «текущей» может быть другая команда.

def open_schedule(team_id: int, iso: str) -> InlineKeyboardMarkup:
    """Просто открыть карточку — без опасных действий рядом."""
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
    """Стартовый экран: список команд и разделы. Всё остальное — в карточке команды."""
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
    """Публикации в каналы: посты и доступ редакторов — не привязано к команде."""
    rows = [[btn("📢 Пост в каналы", "maxpost")]]
    if can_manage_editors:
        rows.append([btn("✍️ Редакторы", "editors")])
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def editors_menu(editors: list) -> InlineKeyboardMarkup:
    """Список редакторов: тап по имени снимает доступ."""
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
    """full=False — карточка для куратора роли: только рабочие разделы."""
    rows = [
        [btn("📅 Служения", f"tm:{team_id}:cat:work")],
        [btn("👥 Команда", f"tm:{team_id}:cat:team")],
    ]
    if full:
        rows.append([btn("🤖 Автопилот", f"tm:{team_id}:cat:auto")])
        rows.append([btn("⚙️ Настройки", f"tm:{team_id}:cat:settings")])
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_work_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📋 Расписания", "sched")],
        [btn("✅ Чек-листы", f"cl:{team_id}")],
        [btn("📊 Приоритет людей", f"tm:{team_id}:priority")],
        [back(f"tm:{team_id}")],
    ])


def team_people_menu(team_id: int, is_superadmin: bool, full: bool = True) -> InlineKeyboardMarkup:
    """full=False — куратор роли: только ростер, без управления командой."""
    rows = [[btn("👥 Люди", "list")]]
    if full:
        rows.append([btn("🎯 Кураторы ролей", f"tm:{team_id}:rcur")])
    if is_superadmin:
        rows.append([btn("⚙️ Роли", f"tm:{team_id}:roles")])
        rows.append([btn("👤 Назначить куратора", f"tm:{team_id}:curator")])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_auto_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🤖 Автопилот", "auto")],
        [btn("⏱ Начало служения", f"tm:{team_id}:service_time")],
        [btn("🧠 Чему я научился", "learn")],
        [back(f"tm:{team_id}")],
    ])


def team_settings_menu(team_id: int, is_superadmin: bool) -> InlineKeyboardMarkup:
    rows = [[btn("🔗 Привязка группы", f"tm:{team_id}:group")]]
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
    rows.append([back(f"tm:{team_id}:cat:team")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_curators_of(team_id: int, key: str, curators: list) -> InlineKeyboardMarkup:
    """curators — [(tg_id, имя)]; тап по куратору снимает его с роли."""
    rows = [
        [btn(f"✖ {name}", f"tm:{team_id}:rcur_del:{key}:{tg_id}")]
        for tg_id, name in curators
    ]
    rows.append([btn("➕ Добавить куратора роли", f"tm:{team_id}:rcur_add:{key}")])
    rows.append([back(f"tm:{team_id}:rcur")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_time_menu(team_id: int, times: dict, service_days: list) -> InlineKeyboardMarkup:
    rows = []
    for weekday in range(7):
        value = times.get(weekday)
        mark = "•" if weekday in service_days else " "
        rows.append([btn(
            f"{mark} {WEEKDAYS[weekday]} · {value or '—'}",
            f"tm:{team_id}:service_time:{weekday}",
        )])
    if times:
        rows.append([btn("🗑 Убрать все дни", f"tm:{team_id}:service_time_clear")])
    rows.append([back(f"tm:{team_id}:cat:auto")])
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
    """Универсальная кнопка отмены, ведущая на произвольный callback_data."""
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
    rows = [[btn(label(p), f"bp:{team_id}:{iso}:{role}:{slot}:{p['id']}")] for p in candidates]
    rows.append([btn("🔓 Снять бронь", f"bp:{team_id}:{iso}:{role}:{slot}:0")])
    rows.append([back(f"br:{team_id}:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- чек-листы ----------

CHECK_ICONS = {"ok": "✅", "issue": "⚠️", "na": "➖", None: "⬜"}


def checklists_menu(team_id: int, entries: list, can_create: bool) -> InlineKeyboardMarkup:
    """entries — [{id, label, iso}]: название ведёт в карточку, ▶️ — в прохождение."""
    rows = []
    for entry in entries:
        row = [btn(entry["label"], f"cl:{team_id}:card:{entry['id']}")]
        if entry.get("iso"):
            row.append(btn("▶️", f"cl:{team_id}:show:{entry['id']}:{entry['iso']}:0:0"))
        rows.append(row)
    if can_create:
        rows.append([btn("➕ Создать чек-лист", f"cl:{team_id}:new")])
    rows.append([back(f"tm:{team_id}:cat:work")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_scope(team_id: int, roles: list, allow_teamwide: bool) -> InlineKeyboardMarkup:
    """Выбор, к чему относится новый чек-лист: вся команда или конкретная роль."""
    rows = []
    if allow_teamwide:
        rows.append([btn("👥 Вся команда", f"cl:{team_id}:new:-")])
    for r in roles:
        rows.append([btn(f"{r.emoji} {r.title}", f"cl:{team_id}:new:{r.key}")])
    rows.append([back(f"cl:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _short_date(iso: str) -> str:
    d = date_cls.fromisoformat(iso)
    return f"{d.day:02d}.{d.month:02d}"


def checklist_screen(
    team_id: int,
    checklist,
    iso: Optional[str],
    items: list,
    can_mark: bool,
    can_edit: bool,
    aid: int = 0,
    page: int = 0,
    pages: int = 1,
) -> InlineKeyboardMarkup:
    """Экран прохождения: только отметки, без редактирования."""
    rows = []
    for item in items:
        icon = CHECK_ICONS.get(item["status"], "⬜")
        label = item["text"]
        if len(label) > 55:
            label = label[:54] + "…"
        if item["archived"]:
            rows.append([btn(
                f"{icon} {label} · удалён",
                f"cl:{team_id}:show:{checklist['id']}:{iso or '-'}:{aid}:{page}",
            )])
            continue
        if can_mark and iso:
            data = (
                f"cl:{team_id}:mark:{checklist['id']}:{iso}:{item['id']}:{aid}:{page}"
            )
        else:
            data = f"cl:{team_id}:show:{checklist['id']}:{iso or '-'}:{aid}:{page}"
        rows.append([btn(f"{icon} {label}", data)])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(btn(
                "⬅️",
                f"cl:{team_id}:show:{checklist['id']}:{iso or '-'}:{aid}:{page - 1}",
            ))
        nav.append(btn(
            f"{page + 1}/{pages}",
            f"cl:{team_id}:show:{checklist['id']}:{iso or '-'}:{aid}:{page}",
        ))
        if page < pages - 1:
            nav.append(btn(
                "➡️",
                f"cl:{team_id}:show:{checklist['id']}:{iso or '-'}:{aid}:{page + 1}",
            ))
        rows.append(nav)
    if can_edit:
        rows.append([btn(
            "⚙️ К карточке", f"cl:{team_id}:card:{checklist['id']}"
        )])
    elif aid:
        rows.append([back(f"clr:{aid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_card_screen(
    team_id: int, checklist, iso: Optional[str]
) -> InlineKeyboardMarkup:
    """Карточка управления: отдельно прохождение, пункты, правило и история."""
    cid = checklist["id"]
    iso_arg = iso or "-"
    rows = []
    if iso:
        rows.append([btn(
            f"▶️ Пройти · {_short_date(iso)}",
            f"cl:{team_id}:show:{cid}:{iso}:0:0",
        )])
    rows.append([
        btn("✏️ Пункты", f"cl:{team_id}:items:{cid}:{iso_arg}:0"),
        btn("⏰ Отправка", f"cl:{team_id}:rule:{cid}:{iso_arg}"),
    ])
    rows.append([
        btn("📅 История", f"cl:{team_id}:history:{cid}:{iso_arg}"),
        btn("📄 Копировать", f"cl:{team_id}:copy:{cid}:{iso_arg}"),
    ])
    if iso:
        rows.append([btn(
            "📤 Отправить сейчас", f"cl:{team_id}:sendnow:{cid}:{iso}"
        )])
    rows.append([btn("🗑 Удалить", f"cl:{team_id}:del:{cid}")])
    rows.append([back(f"cl:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_items_screen(
    team_id: int, checklist, iso: Optional[str], items: list,
    page: int = 0, pages: int = 1,
) -> InlineKeyboardMarkup:
    cid = checklist["id"]
    iso_arg = iso or "-"
    rows = []
    for item in items:
        label = item["text"]
        if len(label) > 35:
            label = label[:34] + "…"
        rows.append([
            btn(
                f"✏️ {label}",
                f"cl:{team_id}:itemedit:{cid}:{item['id']}:{iso_arg}:{page}",
            ),
            btn(
                "↑",
                f"cl:{team_id}:itemup:{cid}:{item['id']}:{iso_arg}:{page}",
            ),
            btn(
                "↓",
                f"cl:{team_id}:itemdown:{cid}:{item['id']}:{iso_arg}:{page}",
            ),
            btn(
                "🗑",
                f"cl:{team_id}:itemdel:{cid}:{item['id']}:{iso_arg}:{page}",
            ),
        ])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(btn("⬅️", f"cl:{team_id}:items:{cid}:{iso_arg}:{page - 1}"))
        nav.append(btn(
            f"{page + 1}/{pages}",
            f"cl:{team_id}:items:{cid}:{iso_arg}:{page}",
        ))
        if page < pages - 1:
            nav.append(btn("➡️", f"cl:{team_id}:items:{cid}:{iso_arg}:{page + 1}"))
        rows.append(nav)
    rows.append([btn(
        "➕ Добавить пункты", f"cl:{team_id}:itemadd:{cid}:{iso_arg}:{page}"
    )])
    rows.append([back(f"cl:{team_id}:card:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_rule_screen(
    team_id: int, checklist, iso: Optional[str], days: set, has_rule: bool
) -> InlineKeyboardMarkup:
    cid = checklist["id"]
    iso_arg = iso or "-"
    rows = [
        [btn("🕘 В конкретное время", f"cl:{team_id}:time_fixed:{cid}:{iso_arg}")],
        [btn("⏳ За N минут до служения", f"cl:{team_id}:time_before:{cid}:{iso_arg}")],
    ]
    if has_rule:
        rows.append([btn("🚫 Не присылать", f"cl:{team_id}:time_off:{cid}:{iso_arg}")])
    day_row = []
    for weekday, label in enumerate(WEEKDAYS):
        icon = "✅" if weekday in days else "⬜"
        day_row.append(btn(
            f"{icon}{label}",
            f"cl:{team_id}:daytoggle:{cid}:{iso_arg}:{weekday}",
        ))
        if len(day_row) == 4:
            rows.append(day_row)
            day_row = []
    if day_row:
        rows.append(day_row)
    if len(days) < 7:
        rows.append([btn("Каждый день", f"cl:{team_id}:daysall:{cid}:{iso_arg}")])
    rows.append([back(f"cl:{team_id}:card:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_history_screen(
    team_id: int, checklist, entries: list
) -> InlineKeyboardMarkup:
    cid = checklist["id"]
    rows = [
        [btn(label, f"cl:{team_id}:show:{cid}:{iso}:0:0")]
        for iso, label in entries
    ]
    rows.append([back(f"cl:{team_id}:card:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_copy_scope(
    team_id: int, checklist_id: int, roles: list, allow_teamwide: bool
) -> InlineKeyboardMarkup:
    rows = []
    if allow_teamwide:
        rows.append([btn("👥 Вся команда", f"cl:{team_id}:copyto:{checklist_id}:-")])
    for r in roles:
        rows.append([
            btn(f"{r.emoji} {r.title}", f"cl:{team_id}:copyto:{checklist_id}:{r.key}")
        ])
    rows.append([back(f"cl:{team_id}:card:{checklist_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def checklist_item_delete_confirm(
    team_id: int, checklist_id: int, item_id: int, iso: Optional[str],
    page: int = 0,
) -> InlineKeyboardMarkup:
    iso = iso or "-"
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn(
            "Да, удалить",
            f"cl:{team_id}:itemdel_yes:{checklist_id}:{item_id}:{iso}:{page}",
        ),
        btn("Отмена", f"cl:{team_id}:items:{checklist_id}:{iso}:{page}"),
    ]])


def checklist_delete_confirm(team_id: int, checklist_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"cl:{team_id}:del:{checklist_id}:yes"),
        btn("Отмена", f"cl:{team_id}:card:{checklist_id}"),
    ]])


def assignment_checklists(aid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📋 Чек-лист", f"clr:{aid}")],
    ])


def open_checklist(team_id: int, checklist_id: int, iso: str, aid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("📋 Открыть чек-лист", f"cl:{team_id}:show:{checklist_id}:{iso}:{aid}"),
    ]])


def person_checklists(assignments: list) -> InlineKeyboardMarkup:
    """assignments — [(assignment_id, date, title)]."""
    rows = [
        [btn(f"📋 {_short_date(iso)} · {title}", f"clr:{aid}")]
        for aid, iso, title in assignments
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def assignment_checklist_menu(aid: int, checklists: list, team_id: int, iso: str) -> InlineKeyboardMarkup:
    rows = [
        [btn(f"{c['title']}", f"cl:{team_id}:show:{c['id']}:{iso}:{aid}")]
        for c in checklists
    ]
    rows.append([back(f"clr:{aid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
