"""Слой работы с SQLite: команды, роли, люди, расписания, назначения.

Бот мультикомандный: у каждой команды свой ростер людей, свой набор ролей
служения и свои настройки автопилота/публикации. `team_id` — сквозной ключ
почти везде. Человек (`people.tg_id`) состоит ровно в одной команде.
"""
import sqlite3
from contextlib import contextmanager
from datetime import date as _date, datetime
from typing import Iterable, Optional

from config import DB_PATH, DEFAULT_ROLES, Role

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL,
    group_chat_id    INTEGER,             -- привязанная телеграм-группа
    group_chat_title TEXT,
    curator_tg_id    INTEGER,             -- куратор команды (tg id), может быть не назначен
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id    INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    key        TEXT NOT NULL,
    emoji      TEXT NOT NULL,
    title      TEXT NOT NULL,
    slots      INTEGER NOT NULL DEFAULT 1,
    plural     TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    pick_from_serving INTEGER NOT NULL DEFAULT 0,
    text_input INTEGER NOT NULL DEFAULT 0,
    UNIQUE (team_id, key)
);
CREATE INDEX IF NOT EXISTS idx_roles_team ON roles(team_id);

-- кураторы отдельных ролей: управляют только слотами и навыками своей роли
-- внутри команды. У роли их может быть несколько, человек может вести несколько ролей.
CREATE TABLE IF NOT EXISTS role_curators (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    role    TEXT NOT NULL,
    tg_id   INTEGER NOT NULL,
    PRIMARY KEY (team_id, role, tg_id)
);
CREATE INDEX IF NOT EXISTS idx_role_curators_tg ON role_curators(tg_id);

CREATE TABLE IF NOT EXISTS people (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id  INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    name     TEXT NOT NULL,
    username TEXT,                       -- без @
    tg_id    INTEGER UNIQUE,             -- заполняется когда человек напишет боту /start
    active   INTEGER NOT NULL DEFAULT 1
);
-- индекс idx_people_team создаётся отдельно (см. _migrate_to_teams): на старой
-- базе колонки team_id ещё нет в момент выполнения этого executescript

CREATE TABLE IF NOT EXISTS skills (
    person_id  INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    is_primary INTEGER NOT NULL DEFAULT 1,   -- 1 = основное служение, 0 = может подменить
    PRIMARY KEY (person_id, role)
);

CREATE TABLE IF NOT EXISTS schedules (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    date    TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT 'draft',    -- reserved | draft | polling | ready | published
    UNIQUE (team_id, date)
);
-- индекс idx_schedules_team_date создаётся отдельно (см. _rebuild_schedules)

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
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    key     TEXT NOT NULL,
    value   TEXT NOT NULL,
    PRIMARY KEY (team_id, key)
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
    reserved    INTEGER NOT NULL DEFAULT 0,
    text_value  TEXT,                        -- значение text_input-роли (например, имя лидера группы)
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
        cols = {r["name"] for r in c.execute("PRAGMA table_info(assignments)")}
        if "reminded_at" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN reminded_at TEXT")
        if "remind_count" not in cols:
            c.execute(
                "ALTER TABLE assignments ADD COLUMN remind_count INTEGER NOT NULL DEFAULT 0"
            )
        if "reserved" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN reserved INTEGER NOT NULL DEFAULT 0")
        if "text_value" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN text_value TEXT")
        role_cols = {r["name"] for r in c.execute("PRAGMA table_info(roles)")}
        if "pick_from_serving" not in role_cols:
            c.execute(
                "ALTER TABLE roles ADD COLUMN pick_from_serving INTEGER NOT NULL DEFAULT 0"
            )
        if "text_input" not in role_cols:
            c.execute(
                "ALTER TABLE roles ADD COLUMN text_input INTEGER NOT NULL DEFAULT 0"
            )
    _migrate_to_teams()
    _fix_dangling_schedule_fk()
    _seed_worship_role()
    with conn() as c:
        c.execute("CREATE INDEX IF NOT EXISTS idx_people_team ON people(team_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_schedules_team_date ON schedules(team_id, date)")


def _seed_worship_role():
    """Разово добавить «Группа прославления» тем командам, у которых её ещё нет —
    эта роль появилась позже типового набора DEFAULT_ROLES, у команд, заведённых
    раньше, её взять неоткуда, кроме как досеять сюда."""
    worship = next((r for r in DEFAULT_ROLES if r.key == "worship"), None)
    if not worship:
        return
    with conn() as c:
        team_ids = [r["id"] for r in c.execute("SELECT id FROM teams")]
        for team_id in team_ids:
            exists = c.execute(
                "SELECT 1 FROM roles WHERE team_id = ? AND key = ?", (team_id, worship.key)
            ).fetchone()
            if exists:
                continue
            max_order = c.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM roles WHERE team_id = ?", (team_id,)
            ).fetchone()[0]
            c.execute(
                """INSERT INTO roles
                       (team_id, key, emoji, title, slots, plural, sort_order, text_input)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 1)""",
                (team_id, worship.key, worship.emoji, worship.title, worship.slots,
                 worship.plural, max_order + 1),
            )


# ---------- миграция с одиночной схемы (одна команда на весь бот) ----------

def _ensure_default_team(c) -> int:
    row = c.execute("SELECT id FROM teams ORDER BY id LIMIT 1").fetchone()
    if row:
        return row["id"]
    cur = c.execute(
        "INSERT INTO teams (name, created_at) VALUES (?, ?)",
        ("По умолчанию", datetime.now().isoformat(timespec="seconds")),
    )
    return cur.lastrowid


def _migrate_to_teams():
    """Проставить team_id старым данным и сконвертировать config.ROLES в БД.

    ALTER TABLE в SQLite не умеет менять UNIQUE/PRIMARY KEY, поэтому у
    schedules/settings, где меняется ограничение уникальности, таблица
    пересобирается заново (см. `_rebuild_schedules`/`_rebuild_settings`),
    а не просто дополняется колонкой, как у people.
    """
    with conn() as c:
        people_cols = {r["name"] for r in c.execute("PRAGMA table_info(people)")}
        schedules_cols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
        settings_cols = {r["name"] for r in c.execute("PRAGMA table_info(settings)")}

    if "team_id" in people_cols and "team_id" in schedules_cols and "team_id" in settings_cols:
        return  # уже мигрировали

    with conn() as c:
        team_id = _ensure_default_team(c)

        if "team_id" not in people_cols:
            c.execute(
                f"ALTER TABLE people ADD COLUMN team_id INTEGER NOT NULL DEFAULT {team_id}"
            )

        existing_roles = {
            r["key"] for r in c.execute("SELECT key FROM roles WHERE team_id = ?", (team_id,))
        }
        for i, role in enumerate(DEFAULT_ROLES):
            if role.key in existing_roles:
                continue
            c.execute(
                """INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order, text_input)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (team_id, role.key, role.emoji, role.title, role.slots, role.plural, i,
                 1 if role.text_input else 0),
            )

    if "team_id" not in schedules_cols:
        _rebuild_schedules(team_id)
    if "team_id" not in settings_cols:
        _rebuild_settings(team_id)


def _rebuild_schedules(team_id: int):
    """Пересоздать schedules с UNIQUE(team_id, date) вместо UNIQUE(date).

    FK на время пересборки выключаем: иначе DROP/RENAME таблицы, на которую
    ссылаются assignments/declines, откажет при включённых foreign_keys.

    legacy_alter_table тоже обязателен: без него современный SQLite при
    ALTER TABLE ... RENAME сам переписывает текст FK во ВСЕХ таблицах,
    которые ссылались на переименованную — то есть assignments/declines
    остались бы жить с REFERENCES "schedules_old"(id) навсегда, ведь именно
    её мы дальше и дропаем. Легаси-режим отключает это самопереписывание.
    """
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA legacy_alter_table = ON")
        c.execute("ALTER TABLE schedules RENAME TO schedules_old")
        c.execute(
            """CREATE TABLE schedules (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                   date TEXT NOT NULL,
                   status TEXT NOT NULL DEFAULT 'draft',
                   UNIQUE (team_id, date)
               )"""
        )
        c.execute(
            f"INSERT INTO schedules (id, team_id, date, status) "
            f"SELECT id, {team_id}, date, status FROM schedules_old"
        )
        c.execute("DROP TABLE schedules_old")
        c.execute("CREATE INDEX IF NOT EXISTS idx_schedules_team_date ON schedules(team_id, date)")
        c.execute(
            "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM schedules) "
            "WHERE name = 'schedules'"
        )
        c.commit()
    finally:
        c.close()


def _rebuild_settings(team_id: int):
    """Пересоздать settings с PRIMARY KEY(team_id, key) вместо PRIMARY KEY(key)."""
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("ALTER TABLE settings RENAME TO settings_old")
        c.execute(
            """CREATE TABLE settings (
                   team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                   key TEXT NOT NULL,
                   value TEXT NOT NULL,
                   PRIMARY KEY (team_id, key)
               )"""
        )
        c.execute(
            f"INSERT INTO settings (team_id, key, value) "
            f"SELECT {team_id}, key, value FROM settings_old"
        )
        c.execute("DROP TABLE settings_old")
        c.commit()
    finally:
        c.close()


def _fix_dangling_schedule_fk():
    """Разовый ремонт баз, где уже случилась описанная в _rebuild_schedules беда:
    assignments/declines остались с REFERENCES "schedules_old"(id) — таблицы,
    которой больше нет, из-за автопереписывания FK при ALTER TABLE RENAME
    без legacy_alter_table. Без ремонта любая INSERT/DELETE, задевающая
    schedule_id, падает с «no such table: main.schedules_old», хотя сама
    schedules в порядке — отсюда «не могу собрать/удалить расписание»."""
    with conn() as c:
        broken = set()
        for name in ("assignments", "declines"):
            row = c.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (name,)
            ).fetchone()
            if row and "schedules_old" in row["sql"]:
                broken.add(name)
    if "assignments" in broken:
        _rebuild_assignments_fk()
    if "declines" in broken:
        _rebuild_declines_fk()


def _rebuild_assignments_fk():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA legacy_alter_table = ON")
        c.execute("ALTER TABLE assignments RENAME TO assignments_old")
        c.execute(
            """CREATE TABLE assignments (
                   id          INTEGER PRIMARY KEY AUTOINCREMENT,
                   schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                   role        TEXT NOT NULL,
                   slot        INTEGER NOT NULL,
                   person_id   INTEGER REFERENCES people(id),
                   status      TEXT NOT NULL DEFAULT 'pending',
                   asked_at    TEXT,
                   reminded_at TEXT,
                   remind_count INTEGER NOT NULL DEFAULT 0,
                   reserved INTEGER NOT NULL DEFAULT 0,
                   text_value TEXT,
                   UNIQUE (schedule_id, role, slot)
               )"""
        )
        c.execute(
            "INSERT INTO assignments (id, schedule_id, role, slot, person_id, status, "
            "asked_at, reminded_at, remind_count, reserved, text_value) "
            "SELECT id, schedule_id, role, slot, person_id, status, asked_at, reminded_at, "
            "remind_count, reserved, text_value FROM assignments_old"
        )
        c.execute("DROP TABLE assignments_old")
        c.execute(
            "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM assignments) "
            "WHERE name = 'assignments'"
        )
        c.commit()
    finally:
        c.close()


def _rebuild_declines_fk():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA legacy_alter_table = ON")
        c.execute("ALTER TABLE declines RENAME TO declines_old")
        c.execute(
            """CREATE TABLE declines (
                   schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                   person_id   INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                   role        TEXT NOT NULL,
                   PRIMARY KEY (schedule_id, person_id, role)
               )"""
        )
        c.execute(
            "INSERT INTO declines (schedule_id, person_id, role) "
            "SELECT schedule_id, person_id, role FROM declines_old"
        )
        c.execute("DROP TABLE declines_old")
        c.commit()
    finally:
        c.close()


# ---------- команды ----------

def create_team(name: str) -> int:
    with conn() as c:
        cur = c.execute(
            "INSERT INTO teams (name, created_at) VALUES (?, ?)",
            (name, datetime.now().isoformat(timespec="seconds")),
        )
        return cur.lastrowid


def get_team(team_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM teams WHERE id = ?", (team_id,)).fetchone()


def team_by_group(chat_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM teams WHERE group_chat_id = ?", (chat_id,)
        ).fetchone()


def all_teams() -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM teams ORDER BY name").fetchall()


def rename_team(team_id: int, name: str):
    with conn() as c:
        c.execute("UPDATE teams SET name = ? WHERE id = ?", (name, team_id))


def set_team_curator(team_id: int, tg_id: Optional[int]):
    with conn() as c:
        c.execute("UPDATE teams SET curator_tg_id = ? WHERE id = ?", (tg_id, team_id))


def set_team_group(team_id: int, chat_id: Optional[int], chat_title: Optional[str]):
    with conn() as c:
        c.execute(
            "UPDATE teams SET group_chat_id = ?, group_chat_title = ? WHERE id = ?",
            (chat_id, chat_title, team_id),
        )


def delete_team(team_id: int):
    """Удалить команду целиком: роли/люди/расписания/настройки уйдут каскадом."""
    with conn() as c:
        c.execute("DELETE FROM teams WHERE id = ?", (team_id,))


# ---------- роли ----------

_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e",
    "ю": "yu", "я": "ya",
})


def _slugify(text: str) -> str:
    """Ключ роли уходит в callback_data кнопок, а там предел 64 байта на всё
    (например, «tm:<id>:rcur_del:<key>:<tg_id>»): только ASCII и не длиннее 24."""
    slug = text.lower().translate(_TRANSLIT)
    slug = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in slug)
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")[:24].rstrip("_") or "role"


def roles_for_team(team_id: int) -> list[Role]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM roles WHERE team_id = ? ORDER BY sort_order, id", (team_id,)
        ).fetchall()
    return [
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"],
             bool(r["pick_from_serving"]), bool(r["text_input"]))
        for r in rows
    ]


def role_by_key(team_id: int, key: str) -> Optional[Role]:
    with conn() as c:
        r = c.execute(
            "SELECT * FROM roles WHERE team_id = ? AND key = ?", (team_id, key)
        ).fetchone()
    return (
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"],
             bool(r["pick_from_serving"]), bool(r["text_input"]))
        if r else None
    )


def add_role(
    team_id: int, emoji: str, title: str, slots: int,
    plural: Optional[str] = None, key: Optional[str] = None,
    text_input: bool = False,
) -> str:
    """key — если задан явно, используется как есть (например, при заполнении
    команды типовым набором ролей — тогда ключи предсказуемы и годятся для
    seed.py/people.json); иначе генерируется из названия."""
    with conn() as c:
        existing = {
            r["key"] for r in c.execute("SELECT key FROM roles WHERE team_id = ?", (team_id,))
        }
        base = key or _slugify(title)
        key = base
        i = 2
        while key in existing:
            key = f"{base}_{i}"
            i += 1
        max_order = c.execute(
            "SELECT COALESCE(MAX(sort_order), -1) FROM roles WHERE team_id = ?", (team_id,)
        ).fetchone()[0]
        c.execute(
            """INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order, text_input)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (team_id, key, emoji, title, slots, plural or title, max_order + 1, 1 if text_input else 0),
        )
        return key


def update_role(
    team_id: int, key: str,
    emoji: Optional[str] = None, title: Optional[str] = None,
    slots: Optional[int] = None, plural: Optional[str] = None,
):
    role = role_by_key(team_id, key)
    if not role:
        return
    with conn() as c:
        c.execute(
            "UPDATE roles SET emoji = ?, title = ?, slots = ?, plural = ? "
            "WHERE team_id = ? AND key = ?",
            (
                emoji if emoji is not None else role.emoji,
                title if title is not None else role.title,
                slots if slots is not None else role.slots,
                plural if plural is not None else role.plural,
                team_id, key,
            ),
        )


def cycle_role_mode(team_id: int, key: str) -> Optional[str]:
    """Переключить, как роль заполняется — по кругу: обычная ("normal") →
    «среди уже занятых» ("serving") → «текст от куратора» ("text") → снова
    обычная. Возвращает новый режим (None, если такой роли нет)."""
    role = role_by_key(team_id, key)
    if not role:
        return None
    if role.text_input:
        new_serving, new_text, mode = False, False, "normal"
    elif role.pick_from_serving:
        new_serving, new_text, mode = False, True, "text"
    else:
        new_serving, new_text, mode = True, False, "serving"
    with conn() as c:
        c.execute(
            "UPDATE roles SET pick_from_serving = ?, text_input = ? WHERE team_id = ? AND key = ?",
            (1 if new_serving else 0, 1 if new_text else 0, team_id, key),
        )
    return mode


def delete_role(team_id: int, key: str):
    """Убрать роль из настроек команды.

    Прошлые назначения и навыки с этим ключом не трогаем (та же логика, что
    и при удалении человека) — просто роль больше не предлагается и не
    попадает в новые расписания. Кураторы этой роли снимаются — курировать
    больше нечего.
    """
    with conn() as c:
        c.execute("DELETE FROM roles WHERE team_id = ? AND key = ?", (team_id, key))
        c.execute("DELETE FROM role_curators WHERE team_id = ? AND role = ?", (team_id, key))


# ---------- кураторы ролей ----------

def add_role_curator(team_id: int, role: str, tg_id: int):
    with conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO role_curators (team_id, role, tg_id) VALUES (?, ?, ?)",
            (team_id, role, tg_id),
        )


def remove_role_curator(team_id: int, role: str, tg_id: int):
    with conn() as c:
        c.execute(
            "DELETE FROM role_curators WHERE team_id = ? AND role = ? AND tg_id = ?",
            (team_id, role, tg_id),
        )


def role_curators(team_id: int, role: str) -> list[int]:
    """tg id кураторов этой роли в команде."""
    with conn() as c:
        rows = c.execute(
            "SELECT tg_id FROM role_curators WHERE team_id = ? AND role = ? ORDER BY rowid",
            (team_id, role),
        ).fetchall()
        return [r["tg_id"] for r in rows]


def curated_roles(team_id: int, tg_id: int) -> set[str]:
    """Ключи ролей команды, которые курирует этот пользователь."""
    with conn() as c:
        rows = c.execute(
            "SELECT role FROM role_curators WHERE team_id = ? AND tg_id = ?", (team_id, tg_id)
        ).fetchall()
        return {r["role"] for r in rows}


def teams_with_curated_roles(tg_id: int) -> set[int]:
    """Команды, в которых пользователь курирует хотя бы одну роль."""
    with conn() as c:
        rows = c.execute(
            "SELECT DISTINCT team_id FROM role_curators WHERE tg_id = ?", (tg_id,)
        ).fetchall()
        return {r["team_id"] for r in rows}


# ---------- обучение на правках оператора ----------

def add_signal(kind: str, person_id: int, role: str, iso_date: str):
    """Запомнить, что сделал оператор (или человек своим ответом)."""
    weekday = _date.fromisoformat(iso_date).weekday()
    with conn() as c:
        c.execute(
            """INSERT INTO signals (kind, person_id, role, weekday, date, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (kind, person_id, role, weekday, iso_date,
             datetime.now().isoformat(timespec="seconds")),
        )


def signals_for_role(team_id: int, role: str) -> list:
    with conn() as c:
        return c.execute(
            """SELECT s.*, p.name FROM signals s JOIN people p ON p.id = s.person_id
               WHERE s.role = ? AND p.team_id = ? ORDER BY s.date DESC""",
            (role, team_id),
        ).fetchall()


def all_signals() -> list:
    with conn() as c:
        return c.execute(
            """SELECT s.*, p.name FROM signals s JOIN people p ON p.id = s.person_id
               ORDER BY s.date DESC"""
        ).fetchall()


def clear_signals(team_id: int, role: Optional[str] = None):
    with conn() as c:
        if role:
            c.execute(
                "DELETE FROM signals WHERE role = ? "
                "AND person_id IN (SELECT id FROM people WHERE team_id = ?)",
                (role, team_id),
            )
        else:
            c.execute(
                "DELETE FROM signals WHERE person_id IN (SELECT id FROM people WHERE team_id = ?)",
                (team_id,),
            )


def manual_edits_count(team_id: int, since_date: str) -> int:
    """Сколько людей оператор поставил вручную начиная с даты.

    Считаем только manual_add: одна замена — это один поставленный человек,
    а не пара «снял + поставил».
    """
    with conn() as c:
        return c.execute(
            "SELECT COUNT(*) FROM signals WHERE kind = 'manual_add' AND date >= ? "
            "AND person_id IN (SELECT id FROM people WHERE team_id = ?)",
            (since_date, team_id),
        ).fetchone()[0]


# ---------- настройки (per-команда) ----------

DEFAULTS = {
    "auto_enabled": "0",        # автопилот включён
    "service_days": "6",        # дни служений: 0=пн … 6=вс, через запятую
    "lead_days": "4",           # за сколько дней собирать расписание и рассылать вопросы
    "auto_publish": "0",        # 1 — публиковать самому, 0 — спрашивать куратора
    "publish_hours": "12",      # за сколько часов до служения публиковать
    "publish_chat": "",         # куда публиковать
    "publish_chat_title": "",
    "publish_thread_id": "",    # тема (топик) форума внутри publish_chat, если задана
    "publish_thread_title": "",
}


def get_setting(team_id: int, key: str) -> str:
    with conn() as c:
        row = c.execute(
            "SELECT value FROM settings WHERE team_id = ? AND key = ?", (team_id, key)
        ).fetchone()
        return row["value"] if row else DEFAULTS.get(key, "")


def set_setting(team_id: int, key: str, value):
    with conn() as c:
        c.execute(
            "INSERT INTO settings (team_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(team_id, key) DO UPDATE SET value = excluded.value",
            (team_id, key, str(value)),
        )


def get_int(team_id: int, key: str) -> int:
    try:
        return int(get_setting(team_id, key))
    except ValueError:
        return int(DEFAULTS.get(key, "0"))


def get_flag(team_id: int, key: str) -> bool:
    return get_setting(team_id, key) == "1"


def service_days(team_id: int) -> list:
    raw = get_setting(team_id, "service_days")
    return sorted({int(x) for x in raw.split(",") if x.strip().isdigit() and 0 <= int(x) <= 6})


# ---------- люди ----------

def add_person_by_tg_id(team_id: int, tg_id: int) -> int:
    """Завести человека по одному telegram id — имя подтянется позже."""
    with conn() as c:
        row = c.execute("SELECT id FROM people WHERE tg_id = ?", (tg_id,)).fetchone()
        if row:
            return row["id"]
        cur = c.execute(
            "INSERT INTO people (team_id, name, tg_id) VALUES (?, ?, ?)",
            (team_id, f"id {tg_id}", tg_id),
        )
        return cur.lastrowid


def upsert_passive_person(
    team_id: int, tg_id: int, username: Optional[str], first_name: Optional[str]
) -> Optional[sqlite3.Row]:
    """Пассивно завести/обновить человека по тому, что бот увидел в группе.

    Роли не трогаем — их куратор расставляет вручную. Если этот tg_id уже
    состоит в ДРУГОЙ команде, ничего не делаем и возвращаем None: аккаунт
    telegram — в одной команде за раз.
    """
    username = (username or "").lstrip("@")
    with conn() as c:
        row = c.execute("SELECT * FROM people WHERE tg_id = ?", (tg_id,)).fetchone()
        if row:
            if row["team_id"] != team_id:
                return None
            placeholder = row["name"].startswith("id ")
            new_name = first_name if (first_name and (placeholder or not row["name"])) else row["name"]
            new_username = username or row["username"]
            c.execute(
                "UPDATE people SET name = ?, username = ? WHERE id = ?",
                (new_name, new_username, row["id"]),
            )
            return c.execute("SELECT * FROM people WHERE id = ?", (row["id"],)).fetchone()
        cur = c.execute(
            "INSERT INTO people (team_id, name, username, tg_id) VALUES (?, ?, ?, ?)",
            (team_id, first_name or f"id {tg_id}", username or None, tg_id),
        )
        return c.execute("SELECT * FROM people WHERE id = ?", (cur.lastrowid,)).fetchone()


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


def add_person(team_id: int, name: str, username: Optional[str], skills: Iterable[tuple[str, bool]]) -> int:
    username = (username or "").lstrip("@") or None
    with conn() as c:
        cur = c.execute(
            "INSERT INTO people (team_id, name, username) VALUES (?, ?, ?)",
            (team_id, name, username),
        )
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
                return by_id            # обе записи живые — не трогаем, разберётся куратор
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


def find_people(team_id: int, query: str) -> list[sqlite3.Row]:
    with conn() as c:
        q = f"%{query}%"
        return c.execute(
            "SELECT * FROM people WHERE team_id = ? AND (name LIKE ? OR ifnull(username,'') LIKE ?) "
            "ORDER BY name",
            (team_id, q, q),
        ).fetchall()


def all_people(team_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM people WHERE team_id = ? ORDER BY name", (team_id,)
        ).fetchall()


def skills_of(person_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM skills WHERE person_id = ?", (person_id,)).fetchall()


def people_for_role(team_id: int, role: str) -> list[sqlite3.Row]:
    """Все активные люди этой команды, которые умеют это служение."""
    with conn() as c:
        return c.execute(
            """SELECT p.*, s.is_primary
               FROM people p JOIN skills s ON s.person_id = p.id
               WHERE s.role = ? AND p.team_id = ? AND p.active = 1""",
            (role, team_id),
        ).fetchall()


# ---------- расписания ----------

def create_schedule(team_id: int, date: str) -> int:
    with conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO schedules (team_id, date) VALUES (?, ?)", (team_id, date)
        )
        return c.execute(
            "SELECT id FROM schedules WHERE team_id = ? AND date = ?", (team_id, date)
        ).fetchone()["id"]


def get_schedule(team_id: int, date: str) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM schedules WHERE team_id = ? AND date = ?", (team_id, date)
        ).fetchone()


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


def schedules_from(team_id: int, date_from: str) -> list:
    with conn() as c:
        return c.execute(
            "SELECT * FROM schedules WHERE team_id = ? AND date >= ? ORDER BY date",
            (team_id, date_from),
        ).fetchall()


def recent_schedules(team_id: int, limit: int, before_date: str) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM schedules WHERE team_id = ? AND date < ? ORDER BY date DESC LIMIT ?",
            (team_id, before_date, limit),
        ).fetchall()


# ---------- назначения ----------

def put_assignment(
    schedule_id: int, role: str, slot: int, person_id: Optional[int], status: str,
    text_value: Optional[str] = None, reserved: bool = False,
):
    with conn() as c:
        c.execute(
            """INSERT INTO assignments (schedule_id, role, slot, person_id, status, text_value, reserved)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(schedule_id, role, slot)
               DO UPDATE SET person_id = excluded.person_id,
                             status = excluded.status,
                             text_value = excluded.text_value,
                             reserved = excluded.reserved,
                             asked_at = NULL,
                             reminded_at = NULL,
                             remind_count = 0""",
            (schedule_id, role, slot, person_id, status, text_value, int(reserved)),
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

    Не фильтруем по команде — фоновый цикл разом напоминает всем во всех
    командах, `team_id` в результате нужен только чтобы потом понять, чей
    это человек (например, для сообщения куратору).
    """
    with conn() as c:
        return c.execute(
            """SELECT a.*, s.date, s.team_id, p.name, p.username, p.tg_id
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
            """SELECT a.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               LEFT JOIN people p ON p.id = a.person_id
               WHERE a.id = ?""",
            (assignment_id,),
        ).fetchone()


def assignments_of(schedule_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT a.*, s.team_id, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               LEFT JOIN people p ON p.id = a.person_id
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


def load_counts(team_id: int, before_date: str, depth: int) -> dict[int, int]:
    """Сколько раз каждый человек этой команды служил в последних `depth` расписаниях."""
    with conn() as c:
        rows = c.execute(
            """SELECT a.person_id, COUNT(*) AS n
               FROM assignments a JOIN schedules s ON s.id = a.schedule_id
               WHERE a.status IN ('pending', 'confirmed')
                 AND a.person_id IS NOT NULL
                 AND s.team_id = ?
                 AND s.date IN (SELECT date FROM schedules
                                WHERE team_id = ? AND date < ?
                                ORDER BY date DESC LIMIT ?)
               GROUP BY a.person_id""",
            (team_id, team_id, before_date, depth),
        ).fetchall()
        return {r["person_id"]: r["n"] for r in rows}


def served_last_time(team_id: int, before_date: str) -> set[int]:
    """Кто служил в самом последнем расписании этой команды до указанной даты."""
    with conn() as c:
        last = c.execute(
            "SELECT id FROM schedules WHERE team_id = ? AND date < ? ORDER BY date DESC LIMIT 1",
            (team_id, before_date),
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
