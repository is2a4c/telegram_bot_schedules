"""Все клавиатуры бота. Логики здесь нет — только то, что видит админ."""
from datetime import date as date_cls, timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import db
from config import ROLES, ROLES_BY_KEY

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_FULL = [
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье",
]


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def back(data: str = "menu") -> InlineKeyboardButton:
    return btn("⬅️ Назад", data)


# ---------- главное меню ----------

def main_menu() -> InlineKeyboardMarkup:
    auto = "🤖 Автопилот: вкл" if db.get_flag("auto_enabled") else "🤖 Автопилот: выкл"
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📋 Расписания", "sched"), btn("👥 Команда", "list")],
        [btn(auto, "auto")],
        [btn("🧠 Чему я научился", "learn"), btn("❓ Как это работает", "howto")],
    ])


def learned_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🗑 Забыть всё выученное", "learn:forget")],
        [back()],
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


def skills_short(person_id: int) -> str:
    parts = []
    for r in ROLES:
        st = skill_state(person_id, r.key)
        if st is True:
            parts.append(r.emoji)
        elif st is False:
            parts.append(f"{r.emoji}*")
    return " ".join(parts) or "без служений"


def label(row) -> str:
    nick = f" @{row['username']}" if row["username"] else ""
    return f"{row['name']}{nick}"


def roster() -> InlineKeyboardMarkup:
    rows = []
    for p in db.all_people():
        mark = "" if p["active"] else "🚫 "
        rows.append([btn(f"{mark}{label(p)} · {skills_short(p['id'])}", f"pp:{p['id']}")])
    rows.append([btn("➕ Добавить человека", "add"), btn("🔄 Подтянуть имена", "sync")])
    rows.append([back()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_add() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[btn("Отмена", "add:cancel")]])


def delete_confirm(person_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("Да, удалить", f"del:{person_id}:yes"), btn("Отмена", f"pp:{person_id}"),
    ]])


def person(person_id: int) -> InlineKeyboardMarkup:
    rows = []
    for r in ROLES:
        st = skill_state(person_id, r.key)
        mark = {True: "✅ основное", False: "➕ подмена", None: "—"}[st]
        rows.append([btn(f"{r.emoji} {r.title}: {mark}", f"sk:{person_id}:{r.key}")])
    p = db.get_person(person_id)
    rows.append([
        btn("🚫 Выключить" if p["active"] else "✅ Включить", f"tg:{person_id}"),
        btn("🗑 Удалить", f"del:{person_id}"),
    ])
    rows.append([back("list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- расписания ----------

def upcoming_dates(count: int = 6) -> list:
    """Ближайшие даты служений по выбранным дням недели."""
    days = db.service_days() or [6]
    today = date_cls.today()
    out = []
    for shift in range(0, 90):
        d = today + timedelta(days=shift)
        if d.weekday() in days:
            out.append(d.isoformat())
            if len(out) >= count:
                break
    return out


def _sched_mark(iso: str) -> str:
    s = db.get_schedule(iso)
    if not s:
        return "—"
    rows = db.assignments_of(s["id"])
    if s["status"] == "published":
        return "опубликовано ✅"
    if s["status"] == "ready":
        return "готово к публикации"
    total = len(rows)
    ok = sum(1 for r in rows if r["status"] == "confirmed")
    gap = sum(1 for r in rows if r["status"] == "vacant")
    if s["status"] == "draft":
        return "черновик" + (f", дыр: {gap}" if gap else "")
    return f"ответили {ok}/{total}" + (f", дыр: {gap}" if gap else "")


def schedules_menu() -> InlineKeyboardMarkup:
    import scheduler
    rows = []
    for iso in upcoming_dates():
        d = date_cls.fromisoformat(iso)
        rows.append([btn(
            f"{scheduler.human_date(iso).lower()}, {WEEKDAYS[d.weekday()].lower()} · {_sched_mark(iso)}",
            f"sc:{iso}",
        )])
    rows.append([back()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def schedule_card(iso: str) -> InlineKeyboardMarkup:
    s = db.get_schedule(iso)
    rows = []
    if not s:
        rows.append([btn("🎲 Собрать расписание", f"mk:{iso}")])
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
    rows.append([back("sched")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def slots_menu(iso: str) -> InlineKeyboardMarkup:
    """Выбор места в расписании, которое нужно переиграть."""
    s = db.get_schedule(iso)
    rows = []
    for a in db.assignments_of(s["id"]):
        role = ROLES_BY_KEY[a["role"]]
        who = a["name"] if a["person_id"] else "— пусто —"
        rows.append([btn(f"{role.emoji} {role.title}: {who}", f"cs:{iso}:{a['role']}:{a['slot']}")])
    rows.append([back(f"sc:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def candidates_menu(iso: str, role_key: str, slot: int, candidates: list) -> InlineKeyboardMarkup:
    rows = []
    for p in candidates:
        mark = "" if p["is_primary"] else "* "
        rows.append([btn(f"{mark}{label(p)}", f"cp:{iso}:{role_key}:{slot}:{p['id']}")])
    if not rows:
        rows.append([btn("Никто больше не умеет это служение", "noop")])
    rows.append([btn("🕳 Оставить пустым", f"cp:{iso}:{role_key}:{slot}:0")])
    rows.append([back(f"ch:{iso}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- автопилот ----------

def auto_menu() -> InlineKeyboardMarkup:
    on = db.get_flag("auto_enabled")
    days = db.service_days()
    days_text = ", ".join(WEEKDAYS[d] for d in days) if days else "не выбраны"
    chat = db.get_setting("publish_chat_title") or db.get_setting("publish_chat") or "не задан"
    pub = "сам публикую" if db.get_flag("auto_publish") else "спрошу тебя"
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("🤖 Автопилот: ВКЛ ✅" if on else "🤖 Автопилот: выкл", "a:toggle")],
        [btn(f"📆 Дни служений: {days_text}", "a:days")],
        [btn(f"⏳ Собирать за {db.get_int('lead_days')} дн.", "a:lead")],
        [btn(f"📤 Публикация: {pub}", "a:pub")],
        [btn(f"🕐 Публиковать за {db.get_int('publish_hours')} ч.", "a:hours")],
        [btn(f"📢 Чат: {chat}", "a:chat")],
        [back()],
    ])


def days_menu() -> InlineKeyboardMarkup:
    chosen = set(db.service_days())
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


def open_schedule(iso: str) -> InlineKeyboardMarkup:
    """Просто открыть карточку — без опасных действий рядом."""
    return InlineKeyboardMarkup(inline_keyboard=[[btn("👀 Открыть расписание", f"sc:{iso}")]])


def publish_prompt(iso: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        btn("📤 Опубликовать", f"pb:{iso}"),
        btn("👀 Посмотреть", f"sc:{iso}"),
    ]])
