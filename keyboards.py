"""Все клавиатуры бота. Логики здесь нет — только то, что видит пользователь."""
from datetime import date as date_cls, timedelta
from typing import Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_FULL = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def back(data: str = "menu") -> InlineKeyboardButton:
    return btn("⬅️ Назад", data)


def learned_menu(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Забыть всё выученное", "learn:forget")],
        [back(f"tm:{team_id}")],
    ])


def forget_confirm() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("Да, забыть", "learn:forget:yes"), btn("Отмена", "learn")],
    ])


# ---------- люди ----------

def skill_state(person_id: int, role_key: str):
    """None — не умеет, True — основное, False — подмена."""
    for s in db.skills_of(person_id):
        if s["role"] == role_key:
            return bool(s["is_primary"])
    return None


def skills_short(person_id: int, team_id: int) -> str:
    parts = []
    for r in db.roles_for_team(team_id):
        if r.text_input:
            continue
        st = skill_state(person_id, r.key)
        if st is True:
            parts.append(r.emoji)
        elif st is False:
            parts.append(f"{r.emoji}*")
    return " ".join(parts) or "без служений"


def label(row) -> str:
    nick = f" @{row['username']}" if row["username"] else ""
    return f"{row['name']}{nick}"


def roster(team_id: int, full: bool = True) -> InlineKeyboardMarkup:
    """full=False — вид для куратора роли: без общих для команды действий."""
    rows = []
    for p in db.all_people(team_id):
        mark = "" if p["active"] else "🚫 "
        rows.append([btn(f"{mark}{label(p)} · {skills_short(p['id'], team_id)}", f"pp:{p['id']}")])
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
    """roles — ключи ролей, которыми можно управлять (куратор роли);
    None — вся команда, вместе с переименованием/выключением/удалением."""
    rows = []
    for r in db.roles_for_team(team_id):
        if r.text_input or (roles is not None and r.key not in roles):
            continue
        st = skill_state(person_id, r.key)
        mark = {True: "✅ основное", False: "➕ подмена", None: "—"}[st]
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
            f"sc:{iso}",
        )])
    rows.append([back(f"tm:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_card(team_id: int, iso: str, full: bool = True) -> InlineKeyboardMarkup:
    """full=False — куратор роли: только замена в своих слотах."""
    s = db.get_schedule(team_id, iso)
    rows = []
    if not full:
        if s and s["status"] != "reserved":
            rows.append([btn("✏️ Заменить", f"ch:{iso}")])
    elif not s or s["status"] == "reserved":
        rows.append([btn("🎲 Собрать расписание", f"mk:{iso}")])
        if s:
            rows.append([btn("🗑 Удалить", f"dl:{iso}")])
    else:
        rows.append([
            btn("🔄 Пересобрать", f"mk:{iso}"),
            btn("✏️ Заменить", f"ch:{iso}"),
        ])
        pending = [a for a in db.assignments_of(s["id"]) if a["status"] == "pending"]
        if pending:
            rows.append([btn(f"📨 Спросить всех ({len(pending)})", f"as:{iso}")])
            rows.append([btn("🔔 Напомнить молчунам", f"rm:{iso}")])
        rows.append([btn("📤 Опубликовать", f"pb:{iso}")])
        rows.append([btn("🗑 Удалить", f"dl:{iso}")])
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
    for a in db.assignments_of(s["id"]):
        if roles is not None and a["role"] not in roles:
            continue
        role = db.role_by_key(team_id, a["role"])
        title = role.title if role else a["role"]
        emoji = role.emoji if role else "•"
        if role and role.text_input:
            who = a["text_value"] or "— пусто —"
        else:
            who = a["name"] if a["person_id"] else "— пусто —"
        rows.append([btn(f"{emoji} {title}: {who}", f"cs:{iso}:{a['role']}:{a['slot']}")])
    rows.append([back(f"sc:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def candidates_menu(iso: str, role_key: str, slot: int, candidates: list) -> InlineKeyboardMarkup:
    rows = []
    for p in candidates:
        mark = "" if p["is_primary"] else "* "
        rows.append([btn(f"{mark}{label(p)}", f"cp:{iso}:{role_key}:{slot}:{p['id']}")])
    rows.append([btn("🕳 Оставить пустым", f"cp:{iso}:{role_key}:{slot}:0")])
    rows.append([back(f"ch:{iso}")])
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
        [btn(f"🕐 Публиковать за {db.get_int(team_id, 'publish_hours')} ч.", "a:hours")],
        [btn(f"📢 Чат: {chat}", "a:chat")],
        [back(f"tm:{team_id}")],
    ])


def days_menu(team_id: int) -> InlineKeyboardMarkup:
    chosen = set(db.service_days(team_id))
    rows, line = [], []
    for i, name in enumerate(WEEKDAYS):
        line.append(btn(("✅ " if i in chosen else "") + name, f"a:day:{i}"))
        if len(line) == 4:
            rows.append(line); line = []
    if line:
        rows.append(line)
    rows.append([back("auto")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def choice_menu(key: str, values: list, current: int, suffix: str) -> InlineKeyboardMarkup:
    rows, line = [], []
    for v in values:
        line.append(btn(("✅ " if v == current else "") + f"{v} {suffix}", f"a:{key}:{v}"))
        if len(line) == 3:
            rows.append(line); line = []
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

def teams_menu(teams: list, is_superadmin: bool) -> InlineKeyboardMarkup:
    """Стартовый экран: список команд. Дальше всё — через карточку команды."""
    rows = []
    for t in teams:
        mark = "👤" if t["curator_tg_id"] else "—"
        group = "📎" if t["group_chat_id"] else "🔗"
        rows.append([btn(f"{group} {t['name']} · куратор {mark}", f"tm:{t['id']}")])
    if is_superadmin:
        rows.append([btn("➕ Создать команду", "team_add")])
    rows.append([btn("❓ Как это работает", "howto")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_card(team_id: int, is_superadmin: bool, full: bool = True) -> InlineKeyboardMarkup:
    """full=False — карточка для куратора роли: только расписания и люди."""
    rows = [[btn("📋 Расписания", "sched"), btn("👥 Люди", "list")]]
    if not full:
        rows.append([back("menu")])
        return InlineKeyboardMarkup(inline_keyboard=rows)
    rows += [
        [btn("🤖 Автопилот", "auto")],
        [btn("🧠 Чему я научился", "learn")],
    ]
    if is_superadmin:
        rows.append([btn("⚙️ Роли", f"tm:{team_id}:roles")])
        rows.append([btn("👤 Назначить куратора", f"tm:{team_id}:curator")])
    rows.append([btn("🎯 Кураторы ролей", f"tm:{team_id}:rcur")])
    rows.append([btn("🔗 Привязка группы", f"tm:{team_id}:group")])
    if is_superadmin:
        rows.append([btn("🗑 Удалить команду", f"tm:{team_id}:del")])
    rows.append([back("menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_curators_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        n = len(db.role_curators(team_id, r.key))
        mark = f"👤 {n}" if n else "—"
        rows.append([btn(f"{r.emoji} {r.title} · {mark}", f"tm:{team_id}:rcur_role:{r.key}")])
    rows.append([back(f"tm:{team_id}")])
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


def team_delete_confirm(team_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"tm:{team_id}:del:yes"), btn("Отмена", f"tm:{team_id}"),
    ]])


def roles_menu(team_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in db.roles_for_team(team_id):
        mode_icon = "✍️" if r.text_input else ("👥" if r.pick_from_serving else "🕐")
        rows.append([
            btn(f"{r.emoji} {r.title} ({r.slots})", f"tm:{team_id}:role_edit:{r.key}"),
            btn(mode_icon, f"tm:{team_id}:role_mode:{r.key}"),
            btn("🗑", f"tm:{team_id}:role_del:{r.key}"),
        ])
    rows.append([btn("➕ Добавить роль", f"tm:{team_id}:role_add")])
    rows.append([back(f"tm:{team_id}")])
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
    assigned = {(a["role"], a["slot"]): a for a in db.assignments_of(s["id"])} if s else {}
    rows = []
    for role in db.roles_for_team(team_id):
        if role.text_input or (roles is not None and role.key not in roles):
            continue
        for slot in range(role.slots):
            a = assigned.get((role.key, slot))
            who = a["name"] if a and a["person_id"] else "свободно"
            mark = "🔒 " if a and a["reserved"] else ""
            rows.append([btn(f"{mark}{role.emoji} {role.title} {slot + 1}: {who}",
                             f"bs:{team_id}:{iso}:{role.key}:{slot}")])
    rows.append([back(f"sc:{iso}:{team_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reservation_candidates(team_id: int, iso: str, role: str, slot: int, candidates: list) -> InlineKeyboardMarkup:
    rows = [[btn(label(p), f"bp:{team_id}:{iso}:{role}:{slot}:{p['id']}")] for p in candidates]
    rows.append([btn("🔓 Снять бронь", f"bp:{team_id}:{iso}:{role}:{slot}:0")])
    rows.append([back(f"br:{team_id}:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
