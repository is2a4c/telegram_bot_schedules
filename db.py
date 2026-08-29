"""Слой работы с SQLite: люди, навыки, расписания, назначения."""
import sqlite3
from contextlib import contextmanager
from typing import Iterable, Optional

from config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL,
    username TEXT,                       -- без @
    tg_id    INTEGER UNIQUE,             -- заполняется когда человек напишет боту /start
    active   INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS skills (
    person_id  INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 1,   -- 1 = основное служение, 0 = может подменить
    PRIMARY KEY (person_id, role)
);

CREATE TABLE IF NOT EXISTS schedules (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    date   TEXT NOT NULL UNIQUE,             -- YYYY-MM-DD
    status TEXT NOT NULL DEFAULT 'draft'     -- draft | polling | published
);

CREATE TABLE IF NOT EXISTS signals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,      -- manual_add | manual_remove | confirm | decline
    person_id  INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    weekday    INTEGER NOT NULL,   -- 0=пн … 6=вс, день служения
    date       TEXT NOT NULL,      -- дата служения, к которому относится сигнал
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_role ON signals(role, person_id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS declines (
    schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    person_id   INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,
    PRIMARY KEY (schedule_id, person_id, role)
);

CREATE TABLE IF NOT EXISTS assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,
    slot        INTEGER NOT NULL,            -- номер слота внутри служения
    person_id   INTEGER REFERENCES people(id),
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed | declined | vacant
    asked_at    TEXT,
    reminded_at TEXT,
    remind_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (schedule_id, role, slot)
);
"""


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("PRAGMA journal_mode = WAL")
    c.execute("PRAGMA busy_timeout = 15000")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)
        # миграция баз, созданных до появления напоминаний
        cols = {r["name"] for r in c.execute("PRAGMA table_info(assignments)")}
        if "reminded_at" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN reminded_at TEXT")
        if "remind_count" not in cols:
            c.execute(
                "ALTER TABLE assignments ADD COLUMN remind_count INTEGER NOT NULL DEFAULT 0"
            )


# ---------- обучение на правках оператора ----------

def add_signal(kind: str, person_id: int, role: str, iso_date: str):
    """Запомнить, что сделал оператор (или человек своим ответом)."""
    from datetime import date as _date, datetime as _dt
    weekday = _date.fromisoformat(iso_date).weekday()
    with conn() as c:
        c.execute(
            """INSERT INTO signals (kind, person_id, role, weekday, date, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (kind, person_id, role, weekday, iso_date,
             _dt.now().isoformat(timespec="seconds")),
        )


def signals_for_role(role: str) -> list:
    with conn() as c:
        return c.execute(
            """SELECT s.*, p.name FROM signals s JOIN people p ON p.id = s.person_id
               WHERE s.role = ? ORDER BY s.date DESC""",
            (role,),
        ).fetchall()


def all_signals() -> list:
    with conn() as c:
        return c.execute(
            """SELECT s.*, p.name FROM signals s JOIN people p ON p.id = s.person_id
               ORDER BY s.date DESC"""
        ).fetchall()


def clear_signals(role: Optional[str] = None):
    with conn() as c:
        if role:
            c.execute("DELETE FROM signals WHERE role = ?", (role,))
        else:
            c.execute("DELETE FROM signals")


def manual_edits_count(since_date: str) -> int:
    """Сколько людей оператор поставил вручную начиная с даты.

    Считаем только manual_add: одна замена — это один поставленный человек,
    а не пара «снял + поставил».
    """
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) FROM signals WHERE kind = 'manual_add' AND date >= ?",
            (since_date,),
        ).fetchone()[0]


# ---------- настройки ----------

DEFAULTS = {
    "auto_enabled": "0",        # автопилот включён
    "service_days": "6",        # дни служений: 0=пн … 6=вс, через запятую
    "lead_days": "4",           # за сколько дней собирать расписание и рассылать вопросы
    "auto_publish": "0",        # 1 — публиковать самому, 0 — спрашивать админа
    "publish_hours": "12",      # за сколько часов до служения публиковать
    "publish_chat": "",         # куда публиковать
    "publish_chat_title": "",
}


def get_setting(key: str) -> str:
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else DEFAULTS.get(key, "")


def set_setting(key: str, value):
    with conn() as c:
        c.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def get_int(key: str) -> int:
    try:
        return int(get_setting(key))
    except ValueError:
        return int(DEFAULTS.get(key, "0"))


def get_flag(key: str) -> bool:
    return get_setting(key) == "1"


def service_days() -> list:
    raw = get_setting("service_days")
    return sorted({int(x) for x in raw.split(",") if x.strip().isdigit() and 0 <= int(x) <= 6})


# ---------- люди ----------

def add_person_by_tg_id(tg_id: int) -> int:
    """Завести человека по одному telegram id — имя подтянется позже."""
    with conn() as c:
        row = c.execute("SELECT id FROM people WHERE tg_id = ?", (tg_id,)).fetchone()
        if row:
            return row["id"]
        cur = c.execute(
            "INSERT INTO people (name, tg_id) VALUES (?, ?)", (f"id {tg_id}", tg_id)
        )
        return cur.lastrowid


def get_person_by_tg_id(tg_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM people WHERE tg_id = ?", (tg_id,)).fetchone()


def update_identity(person_id: int, name: Optional[str], username: Optional[str]):
    """Обновить имя/ник, не затирая уже заданное вручную пустыми значениями."""
    with conn() as c:
        row = c.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
        if not row:
            return
        # имя-заглушку («id 12345») всегда заменяем на настоящее
        placeholder = row["name"].startswith("id ")
        new_name = name if (name and (placeholder or not row["name"])) else row["name"]
        new_username = (username or "").lstrip("@") or row["username"]
        c.execute(
            "UPDATE people SET name = ?, username = ? WHERE id = ?",
            (new_name, new_username, person_id),
        )


def rename(person_id: int, name: str):
    with conn() as c:
        c.execute("UPDATE people SET name = ? WHERE id = ?", (name, person_id))


def delete_person(person_id: int):
    """Удалить человека из команды.

    В assignments нет каскада — иначе пропала бы история прошлых расписаний.
    Поэтому будущие назначения освобождаем, прошедшие оставляем как есть,
    просто без ссылки на человека.
    """
    from datetime import date as _date
    today = _date.today().isoformat()
    with conn() as c:
        c.execute(
            """UPDATE assignments SET person_id = NULL, status = 'vacant'
               WHERE person_id = ?
                 AND schedule_id IN (SELECT id FROM schedules WHERE date >= ?)""",
            (person_id, today),
        )
        c.execute(
            "UPDATE assignments SET person_id = NULL WHERE person_id = ?", (person_id,)
        )
        c.execute("DELETE FROM people WHERE id = ?", (person_id,))


def add_person(name: str, username: Optional[str], skills: Iterable[tuple[str, bool]]) -> int:
    username = (username or "").lstrip("@") or None
    with conn() as c:
        cur = c.execute("INSERT INTO people (name, username) VALUES (?, ?)", (name, username))
        pid = cur.lastrowid
        for role, primary in skills:
            c.execute(
                "INSERT OR REPLACE INTO skills (person_id, role, is_primary) VALUES (?, ?, ?)",
                (pid, role, 1 if primary else 0),
            )
        return pid


def set_skill(person_id: int, role: str, is_primary: bool):
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO skills (person_id, role, is_primary) VALUES (?, ?, ?)",
            (person_id, role, 1 if is_primary else 0),
        )


def drop_skill(person_id: int, role: str):
    with conn() as c:
        c.execute("DELETE FROM skills WHERE person_id = ? AND role = ?", (person_id, role))


def set_active(person_id: int, active: bool):
    with conn() as c:
        c.execute("UPDATE people SET active = ? WHERE id = ?", (1 if active else 0, person_id))


def bind_tg_id(username: str, tg_id: int) -> Optional[sqlite3.Row]:
    """Привязать telegram id к человеку по username (вызывается на /start)."""
    username = (username or "").lstrip("@")
    if not username:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT * FROM people WHERE lower(username) = lower(?)", (username,)
        ).fetchone()
        if row:
            c.execute("UPDATE people SET tg_id = ? WHERE id = ?", (tg_id, row["id"]))
        return row


def link_person(tg_id: int, username: Optional[str], first_name: Optional[str]):
    """Связать написавшего с его записью: по нику, иначе по tg_id.

    Если человек уже был заведён по нику, а его telegram id висел отдельной
    записью-заглушкой (без служений), заглушку убираем — иначе получим двойника.
    """
    username = (username or "").lstrip("@")
    with conn() as c:
        by_nick = None
        if username:
            by_nick = c.execute(
                "SELECT * FROM people WHERE lower(username) = lower(?)", (username,)
            ).fetchone()
        by_id = c.execute("SELECT * FROM people WHERE tg_id = ?", (tg_id,)).fetchone()

        if by_nick and by_id and by_nick["id"] != by_id["id"]:
            stub = not c.execute(
                "SELECT 1 FROM skills WHERE person_id = ?", (by_id["id"],)
            ).fetchone()
            if stub:
                c.execute("DELETE FROM people WHERE id = ?", (by_id["id"],))
            else:
                return by_id            # обе записи живые — не трогаем, разберётся админ
        target = by_nick or by_id
        if not target:
            return None
        c.execute(
            "UPDATE people SET tg_id = ?, username = ? WHERE id = ?",
            (tg_id, username or target["username"], target["id"]),
        )
        return c.execute("SELECT * FROM people WHERE id = ?", (target["id"],)).fetchone()


def get_person(person_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()


def find_people(query: str) -> list[sqlite3.Row]:
    with conn() as c:
        q = f"%{query}%"
        return c.execute(
            "SELECT * FROM people WHERE name LIKE ? OR ifnull(username,'') LIKE ? ORDER BY name",
            (q, q),
        ).fetchall()


def all_people() -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM people ORDER BY name").fetchall()


def skills_of(person_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM skills WHERE person_id = ?", (person_id,)).fetchall()


def people_for_role(role: str) -> list[sqlite3.Row]:
    """Все активные люди, которые умеют это служение."""
    with conn() as c:
        return c.execute(
            """SELECT p.*, s.is_primary
               FROM people p JOIN skills s ON s.person_id = p.id
               WHERE s.role = ? AND p.active = 1""",
            (role,),
        ).fetchall()


# ---------- расписания ----------

def create_schedule(date: str) -> int:
    with conn() as c:
        c.execute("INSERT OR IGNORE INTO schedules (date) VALUES (?)", (date,))
        return c.execute("SELECT id FROM schedules WHERE date = ?", (date,)).fetchone()["id"]


def get_schedule(date: str) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM schedules WHERE date = ?", (date,)).fetchone()


def get_schedule_by_id(schedule_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()


def set_schedule_status(schedule_id: int, status: str):
    with conn() as c:
        c.execute("UPDATE schedules SET status = ? WHERE id = ?", (status, schedule_id))


def delete_schedule(schedule_id: int):
    with conn() as c:
        c.execute("DELETE FROM assignments WHERE schedule_id = ?", (schedule_id,))
        c.execute("DELETE FROM declines WHERE schedule_id = ?", (schedule_id,))
        c.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))


def schedules_from(date_from: str) -> list:
    with conn() as c:
        return c.execute(
            "SELECT * FROM schedules WHERE date >= ? ORDER BY date", (date_from,)
        ).fetchall()


def recent_schedules(limit: int, before_date: str) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM schedules WHERE date < ? ORDER BY date DESC LIMIT ?",
            (before_date, limit),
        ).fetchall()


# ---------- назначения ----------

def put_assignment(schedule_id: int, role: str, slot: int, person_id: Optional[int], status: str):
    with conn() as c:
        c.execute(
            """INSERT INTO assignments (schedule_id, role, slot, person_id, status)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(schedule_id, role, slot)
               DO UPDATE SET person_id = excluded.person_id,
                             status = excluded.status,
                             asked_at = NULL,
                             reminded_at = NULL,
                             remind_count = 0""",
            (schedule_id, role, slot, person_id, status),
        )


def set_assignment_status(assignment_id: int, status: str):
    with conn() as c:
        c.execute("UPDATE assignments SET status = ? WHERE id = ?", (status, assignment_id))


def mark_asked(assignment_id: int, when: str):
    with conn() as c:
        c.execute(
            """UPDATE assignments
               SET asked_at = ?, reminded_at = NULL, remind_count = 0
               WHERE id = ?""",
            (when, assignment_id),
        )


def mark_reminded(assignment_id: int, when: str):
    with conn() as c:
        c.execute(
            """UPDATE assignments
               SET reminded_at = ?, remind_count = remind_count + 1
               WHERE id = ?""",
            (when, assignment_id),
        )


def pending_reminders(now_iso: str, silent_before: str, today: str, max_count: int) -> list:
    """Кому пора напомнить: спросили давно, ответа нет, служение ещё не прошло.

    `silent_before` — момент, раньше которого должен быть последний контакт
    (asked_at или reminded_at), чтобы напоминание стало уместным.
    """
    with conn() as c:
        return c.execute(
            """SELECT a.*, s.date, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE a.status = 'pending'
                 AND a.asked_at IS NOT NULL
                 AND p.tg_id IS NOT NULL
                 AND p.active = 1
                 AND s.date >= ?
                 AND coalesce(a.reminded_at, a.asked_at) < ?
                 AND a.remind_count < ?
               ORDER BY s.date, a.role, a.slot""",
            (today, silent_before, max_count),
        ).fetchall()


def get_assignment(assignment_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT a.*, s.date, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               LEFT JOIN people p ON p.id = a.person_id
               WHERE a.id = ?""",
            (assignment_id,),
        ).fetchone()


def assignments_of(schedule_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT a.*, p.name, p.username, p.tg_id
               FROM assignments a LEFT JOIN people p ON p.id = a.person_id
               WHERE a.schedule_id = ? ORDER BY a.role, a.slot""",
            (schedule_id,),
        ).fetchall()


def busy_people(schedule_id: int) -> set[int]:
    """Кто уже занят в этот день (назначен или подтвердил)."""
    with conn() as c:
        rows = c.execute(
            """SELECT person_id FROM assignments
               WHERE schedule_id = ? AND person_id IS NOT NULL
                 AND status IN ('pending', 'confirmed')""",
            (schedule_id,),
        ).fetchall()
        return {r["person_id"] for r in rows}


def add_decline(schedule_id: int, person_id: int, role: str):
    """Отказ живёт отдельно от назначения — слот может быть перезаписан заменой."""
    with conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO declines (schedule_id, person_id, role) VALUES (?, ?, ?)",
            (schedule_id, person_id, role),
        )


def declined_people(schedule_id: int, role: Optional[str] = None) -> set:
    """Кто уже отказался в этот день (по конкретному служению или вообще)."""
    with conn() as c:
        if role:
            rows = c.execute(
                "SELECT person_id FROM declines WHERE schedule_id = ? AND role = ?",
                (schedule_id, role),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT person_id FROM declines WHERE schedule_id = ?", (schedule_id,)
            ).fetchall()
        return {r["person_id"] for r in rows}


def load_counts(before_date: str, depth: int) -> dict[int, int]:
    """Сколько раз каждый человек служил в последних `depth` расписаниях."""
    with conn() as c:
        rows = c.execute(
            """SELECT a.person_id, COUNT(*) AS n
               FROM assignments a JOIN schedules s ON s.id = a.schedule_id
               WHERE a.status IN ('pending', 'confirmed')
                 AND a.person_id IS NOT NULL
                 AND s.date IN (SELECT date FROM schedules WHERE date < ?
                                ORDER BY date DESC LIMIT ?)
               GROUP BY a.person_id""",
            (before_date, depth),
        ).fetchall()
        return {r["person_id"]: r["n"] for r in rows}


def served_last_time(before_date: str) -> set[int]:
    """Кто служил в самом последнем расписании до указанной даты."""
    with conn() as c:
        last = c.execute(
            "SELECT id FROM schedules WHERE date < ? ORDER BY date DESC LIMIT 1",
            (before_date,),
        ).fetchone()
        if not last:
            return set()
        rows = c.execute(
            """SELECT person_id FROM assignments
               WHERE schedule_id = ? AND status IN ('pending', 'confirmed')
                 AND person_id IS NOT NULL""",
            (last["id"],),
        ).fetchall()
        return {r["person_id"] for r in rows}
