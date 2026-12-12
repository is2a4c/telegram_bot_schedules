"""Слой работы с SQLite: команды, роли, люди, расписания, назначения.

Бот мультикомандный: у каждой команды свой ростер людей, свой набор ролей
служения и свои настройки автопилота/публикации. `team_id` — сквозной ключ
почти везде. Человек (`people.tg_id`) состоит ровно в одной команде.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import date as _date
from typing import Iterable, Optional

from config import DB_PATH, DEFAULT_ROLES, Role
from notifications import local_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS deferred_questions (
    assignment_id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL
);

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
    active   INTEGER NOT NULL DEFAULT 1,
    keyboard_sent INTEGER NOT NULL DEFAULT 0,  -- показали ли кнопку «Не смогу»
    created_at TEXT
);
-- индекс idx_people_team создаётся отдельно (см. _migrate_to_teams): на старой
-- базе колонки team_id ещё нет в момент выполнения этого executescript

CREATE TABLE IF NOT EXISTS skills (
    person_id  INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,
    mastery    TEXT NOT NULL DEFAULT 'responsible',  -- responsible | trainee
    PRIMARY KEY (person_id, role)
);

CREATE TABLE IF NOT EXISTS schedules (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    date    TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT 'draft',    -- reserved | draft | polling | ready | published
    description TEXT,
    published_chat_id TEXT,
    published_message_id INTEGER,
    published_version INTEGER NOT NULL DEFAULT 0,
    published_snapshot TEXT,
    publish_notice_sent INTEGER NOT NULL DEFAULT 0,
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

-- настройки вне команд: например, канал MAX, куда публикуются трансляции
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- сообщения, которые бот уже создал на одной площадке: по ним зеркалирование
-- понимает, что это его собственный пост, и не пересылает его обратно
CREATE TABLE IF NOT EXISTS mirror_map (
    target    TEXT NOT NULL,            -- tg | max
    target_id TEXT NOT NULL,
    source    TEXT NOT NULL DEFAULT '', -- tg | max | manual
    source_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mirror_target ON mirror_map(target, target_id);

-- редакторы MAX: могут публиковать посты с трансляциями, но не настраивать канал
CREATE TABLE IF NOT EXISTS editors (
    tg_id    INTEGER PRIMARY KEY,
    name     TEXT NOT NULL DEFAULT '',
    username TEXT,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS declines (
    schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    person_id   INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    role        TEXT NOT NULL,
    PRIMARY KEY (schedule_id, person_id, role)
);

-- вопросы «кто сможет послужить в этот день»: один вопрос на человека и
-- роль. Отвечает первый — он и занимает свободный слот роли; остальным
-- неответившим вопрос удаляется.
CREATE TABLE IF NOT EXISTS polls (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id          INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    role                 TEXT NOT NULL,
    person_id            INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    status               TEXT NOT NULL DEFAULT 'pending', -- pending | yes | no | closed
    message_id           INTEGER,
    reminder_message_id  INTEGER,
    kind                 TEXT NOT NULL DEFAULT 'responsible',
    assignment_id        INTEGER,
    created_at           TEXT NOT NULL,
    reminded_at          TEXT,
    remind_count         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (schedule_id, role, person_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_polls_schedule ON polls(schedule_id, role);
CREATE INDEX IF NOT EXISTS idx_polls_person ON polls(person_id);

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
    kind        TEXT NOT NULL DEFAULT 'responsible',  -- responsible | trainee
    source      TEXT NOT NULL DEFAULT 'auto',  -- auto | curator
    message_id  INTEGER,
    escalated_at TEXT,
    UNIQUE (schedule_id, role, kind, slot)
);
CREATE INDEX IF NOT EXISTS idx_assignments_person ON assignments(person_id, status);

-- чек-листы (трекеры задач): role NULL — общекомандный, иначе — на роль.
-- Пункты общие для всех служений, отметки — отдельные на каждую дату.
CREATE TABLE IF NOT EXISTS checklists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    team_id    INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    role       TEXT,
    title      TEXT NOT NULL,
    send_time  TEXT,                  -- ЧЧ:ММ, когда присылать ответственным
    send_before INTEGER,              -- или за сколько минут до служения
    weekdays   TEXT,                  -- «0,6» — только эти дни; NULL — каждый день
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_checklists_team ON checklists(team_id);

CREATE TABLE IF NOT EXISTS checklist_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    checklist_id INTEGER NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    text         TEXT NOT NULL,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    archived     INTEGER NOT NULL DEFAULT 0  -- удалённый пункт остаётся в истории
);
CREATE INDEX IF NOT EXISTS idx_checklist_items ON checklist_items(checklist_id);

CREATE TABLE IF NOT EXISTS checklist_marks (
    item_id     INTEGER NOT NULL REFERENCES checklist_items(id) ON DELETE CASCADE,
    schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    status      TEXT NOT NULL,               -- ok | issue
    tg_id       INTEGER,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (item_id, schedule_id)
);

-- кому и по какому служению уже автоматически прислали чек-лист
CREATE TABLE IF NOT EXISTS checklist_sends (
    checklist_id INTEGER NOT NULL REFERENCES checklists(id) ON DELETE CASCADE,
    schedule_id  INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    tg_id        INTEGER NOT NULL,
    sent_at      TEXT NOT NULL,
    failed       INTEGER NOT NULL DEFAULT 0,
    reminded_at  TEXT,
    escalated_at TEXT,
    failure_notified_at TEXT,
    reported_at  TEXT,
    PRIMARY KEY (checklist_id, schedule_id, tg_id)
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
        if "kind" not in cols:
            c.execute(
                "ALTER TABLE assignments ADD COLUMN kind TEXT NOT NULL DEFAULT 'responsible'"
            )
        if "source" not in cols:
            c.execute(
                "ALTER TABLE assignments ADD COLUMN source TEXT NOT NULL DEFAULT 'auto'"
            )
        if "message_id" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN message_id INTEGER")
        if "escalated_at" not in cols:
            c.execute("ALTER TABLE assignments ADD COLUMN escalated_at TEXT")
        people_cols = {r["name"] for r in c.execute("PRAGMA table_info(people)")}
        if "keyboard_sent" not in people_cols:
            c.execute(
                "ALTER TABLE people ADD COLUMN keyboard_sent INTEGER NOT NULL DEFAULT 0"
            )
        if "created_at" not in people_cols:
            c.execute("ALTER TABLE people ADD COLUMN created_at TEXT")
        skill_cols = {r["name"] for r in c.execute("PRAGMA table_info(skills)")}
        if "mastery" not in skill_cols:
            c.execute(
                "ALTER TABLE skills ADD COLUMN mastery TEXT NOT NULL DEFAULT 'responsible'"
            )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_trainee_role "
            "ON skills(person_id) WHERE mastery = 'trainee'"
        )
        checklist_cols = {r["name"] for r in c.execute("PRAGMA table_info(checklists)")}
        if "send_time" not in checklist_cols:
            c.execute("ALTER TABLE checklists ADD COLUMN send_time TEXT")
        if "send_before" not in checklist_cols:
            c.execute("ALTER TABLE checklists ADD COLUMN send_before INTEGER")
        if "weekdays" not in checklist_cols:
            c.execute("ALTER TABLE checklists ADD COLUMN weekdays TEXT")
        send_cols = {r["name"] for r in c.execute("PRAGMA table_info(checklist_sends)")}
        if "failed" not in send_cols:
            c.execute(
                "ALTER TABLE checklist_sends ADD COLUMN failed INTEGER NOT NULL DEFAULT 0"
            )
        if "reminded_at" not in send_cols:
            c.execute("ALTER TABLE checklist_sends ADD COLUMN reminded_at TEXT")
        if "escalated_at" not in send_cols:
            c.execute("ALTER TABLE checklist_sends ADD COLUMN escalated_at TEXT")
        if "failure_notified_at" not in send_cols:
            c.execute("ALTER TABLE checklist_sends ADD COLUMN failure_notified_at TEXT")
        if "reported_at" not in send_cols:
            c.execute("ALTER TABLE checklist_sends ADD COLUMN reported_at TEXT")
        poll_cols = {r["name"] for r in c.execute("PRAGMA table_info(polls)")}
        if "kind" not in poll_cols:
            c.execute(
                "ALTER TABLE polls ADD COLUMN kind TEXT NOT NULL DEFAULT 'responsible'"
            )
        if "assignment_id" not in poll_cols:
            c.execute("ALTER TABLE polls ADD COLUMN assignment_id INTEGER")
        item_cols = {r["name"] for r in c.execute("PRAGMA table_info(checklist_items)")}
        if "archived" not in item_cols:
            c.execute(
                "ALTER TABLE checklist_items ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
            )
    _migrate_to_teams()
    # Новые колонки добавляем после _migrate_to_teams(): иначе _rebuild_schedules
    # пересоздаёт старую таблицу без team_id и теряет эти колонки до перезапуска.
    with conn() as c:
        schedule_cols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
        for column, definition in (
            ("description", "TEXT"),
            ("published_chat_id", "TEXT"),
            ("published_message_id", "INTEGER"),
            ("published_version", "INTEGER NOT NULL DEFAULT 0"),
            ("published_snapshot", "TEXT"),
            ("publish_notice_sent", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in schedule_cols:
                c.execute(f"ALTER TABLE schedules ADD COLUMN {column} {definition}")
    _fix_dangling_schedule_fk()
    with conn() as c:
        row = c.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'assignments'"
        ).fetchone()
        normalized = "".join((row["sql"] or "").split())
    if "UNIQUE(schedule_id,role,kind,slot)" not in normalized:
        _rebuild_assignments()
    with conn() as c:
        poll_row = c.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'polls'"
        ).fetchone()
        poll_sql = "".join((poll_row["sql"] or "").split()) if poll_row else ""
    if "UNIQUE(schedule_id,role,person_id,kind)" not in poll_sql:
        _rebuild_polls()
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
                       (team_id, key, emoji, title, slots, plural, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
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
        ("По умолчанию", local_now().isoformat(timespec="seconds")),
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
                """INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (team_id, role.key, role.emoji, role.title, role.slots, role.plural, i),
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
        old_cols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
        optional_defs = {
            "description": "TEXT",
            "published_chat_id": "TEXT",
            "published_message_id": "INTEGER",
            "published_version": "INTEGER NOT NULL DEFAULT 0",
            "published_snapshot": "TEXT",
            "publish_notice_sent": "INTEGER NOT NULL DEFAULT 0",
        }
        extra_cols = [col for col in optional_defs if col in old_cols]
        extra_ddl = "".join(f",\n                   {col} {optional_defs[col]}" for col in extra_cols)
        c.execute("ALTER TABLE schedules RENAME TO schedules_old")
        c.execute(
            f"""CREATE TABLE schedules (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                   date TEXT NOT NULL,
                   status TEXT NOT NULL DEFAULT 'draft'{extra_ddl},
                   UNIQUE (team_id, date)
               )"""
        )
        columns = ", ".join(("id", "team_id", "date", "status", *extra_cols))
        select_cols = ", ".join(
            f"{team_id}" if col == "team_id" else col for col in columns.split(", ")
        )
        c.execute(f"INSERT INTO schedules ({columns}) SELECT {select_cols} FROM schedules_old")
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
        _rebuild_assignments()
    if "declines" in broken:
        _rebuild_declines_fk()


def _rebuild_assignments():
    """Пересоздать assignments с уникальностью (schedule_id, role, kind, slot).

    Стажёры нумеруются отдельно от ответственных внутри роли: при росте числа
    слотов роли новые ответственные больше не перезаписывают стажёров.
    """
    with conn() as old:
        old_cols = {r["name"] for r in old.execute("PRAGMA table_info(assignments)")}
        rows = [dict(r) for r in old.execute("SELECT * FROM assignments ORDER BY id")]

    trainee_slots: dict[tuple[int, str], int] = {}
    for row in rows:
        if row.get("kind", "responsible") == "trainee":
            key = (row["schedule_id"], row["role"])
            row["slot"] = trainee_slots.get(key, 0)
            trainee_slots[key] = row["slot"] + 1

    def value(row: dict, column: str, default):
        return row[column] if column in old_cols else default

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
                   kind TEXT NOT NULL DEFAULT 'responsible',
                   source TEXT NOT NULL DEFAULT 'auto',
                   message_id INTEGER,
                   escalated_at TEXT,
                   UNIQUE (schedule_id, role, kind, slot)
               )"""
        )
        c.executemany(
            "INSERT INTO assignments (id, schedule_id, role, slot, person_id, status, "
            "asked_at, reminded_at, remind_count, reserved, kind, source, message_id, escalated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    r["id"], r["schedule_id"], r["role"], r["slot"],
                    value(r, "person_id", None), value(r, "status", "pending"),
                    value(r, "asked_at", None), value(r, "reminded_at", None),
                    value(r, "remind_count", 0), value(r, "reserved", 0),
                    value(r, "kind", "responsible"), value(r, "source", "auto"),
                    value(r, "message_id", None), value(r, "escalated_at", None),
                )
                for r in rows
            ],
        )
        c.execute("DROP TABLE assignments_old")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_assignments_person ON assignments(person_id, status)"
        )
        c.execute(
            "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM assignments) "
            "WHERE name = 'assignments'"
        )
        c.commit()
    finally:
        c.close()


def _rebuild_polls():
    """Пересоздать polls с уникальностью (schedule_id, role, person_id, kind)."""
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA legacy_alter_table = ON")
        c.execute("ALTER TABLE polls RENAME TO polls_old")
        c.execute(
            """CREATE TABLE polls (
                   id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                   schedule_id          INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
                   role                 TEXT NOT NULL,
                   person_id            INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                   status               TEXT NOT NULL DEFAULT 'pending',
                   message_id           INTEGER,
                   reminder_message_id  INTEGER,
                   kind                 TEXT NOT NULL DEFAULT 'responsible',
                   assignment_id        INTEGER,
                   created_at           TEXT NOT NULL,
                   reminded_at          TEXT,
                   remind_count         INTEGER NOT NULL DEFAULT 0,
                   UNIQUE (schedule_id, role, person_id, kind)
               )"""
        )
        c.execute(
            "INSERT INTO polls (id, schedule_id, role, person_id, status, message_id, "
            "reminder_message_id, kind, assignment_id, created_at, reminded_at, remind_count) "
            "SELECT id, schedule_id, role, person_id, status, message_id, reminder_message_id, "
            "COALESCE(kind, 'responsible'), assignment_id, created_at, reminded_at, "
            "COALESCE(remind_count, 0) FROM polls_old ORDER BY id"
        )
        c.execute("DROP TABLE polls_old")
        c.execute("CREATE INDEX IF NOT EXISTS idx_polls_schedule ON polls(schedule_id, role)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_polls_person ON polls(person_id)")
        c.execute(
            "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM polls) "
            "WHERE name = 'polls'"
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
            (name, local_now().isoformat(timespec="seconds")),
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
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"])
        for r in rows
    ]


def role_by_key(team_id: int, key: str) -> Optional[Role]:
    with conn() as c:
        r = c.execute(
            "SELECT * FROM roles WHERE team_id = ? AND key = ?", (team_id, key)
        ).fetchone()
    return (
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"])
        if r else None
    )


def add_role(
    team_id: int, emoji: str, title: str, slots: int,
    plural: Optional[str] = None, key: Optional[str] = None,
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
            """INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (team_id, key, emoji, title, slots, plural or title, max_order + 1),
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
        c.execute("DELETE FROM checklists WHERE team_id = ? AND role = ?", (team_id, key))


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
             local_now().isoformat(timespec="seconds")),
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
    "auto_publish": "1",        # 1 — публиковать самому, 0 — спрашивать куратора
    "publish_hours": "24",      # за сколько часов до служения публиковать
    "publish_chat": "",         # куда публиковать
    "publish_chat_title": "",
    "publish_thread_id": "",    # тема (топик) форума внутри publish_chat, если задана
    "publish_thread_title": "",
    "service_start_time": "",   # ЧЧ:ММ, во сколько начинается служение (для чек-листов)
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


def get_app_setting(key: str, default: str = "") -> str:
    with conn() as c:
        row = c.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_app_setting(key: str, value):
    with conn() as c:
        c.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def mirror_add(target: str, target_id, source: str = "", source_id=None):
    """Запомнить сообщение, созданное ботом: его не нужно зеркалировать обратно."""
    target_id = str(target_id or "")
    if not target_id:
        return
    with conn() as c:
        c.execute(
            "INSERT INTO mirror_map (target, target_id, source, source_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (target, target_id, source, str(source_id or ""),
             local_now().isoformat(timespec="seconds")),
        )


def mirror_known(target: str, target_id) -> bool:
    target_id = str(target_id or "")
    if not target_id:
        return False
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM mirror_map WHERE target = ? AND target_id = ? LIMIT 1",
            (target, target_id),
        ).fetchone()
    return row is not None


def all_editors() -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM editors ORDER BY name, tg_id").fetchall()


def is_editor(tg_id: int) -> bool:
    with conn() as c:
        return c.execute("SELECT 1 FROM editors WHERE tg_id = ?", (tg_id,)).fetchone() is not None


def add_editor(tg_id: int, name: Optional[str], username: Optional[str]):
    with conn() as c:
        c.execute(
            "INSERT INTO editors (tg_id, name, username, added_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name = excluded.name, username = excluded.username",
            (tg_id, name or f"id {tg_id}", username or None,
             local_now().isoformat(timespec="seconds")),
        )


def remove_editor(tg_id: int):
    with conn() as c:
        c.execute("DELETE FROM editors WHERE tg_id = ?", (tg_id,))


def find_person_by_username(username: str) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM people WHERE lower(username) = lower(?) LIMIT 1", (username,)
        ).fetchone()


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


def _normalize_clock(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    hours, minutes = int(parts[0]), int(parts[1])
    if hours > 23 or minutes > 59:
        return None
    return f"{hours:02d}:{minutes:02d}"


def service_start_times(team_id: int) -> dict[int, str]:
    """Время начала служения по дням недели: {0=пн … 6=вс: "ЧЧ:ММ"}."""
    raw = get_setting(team_id, "service_start_time").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        result = {}
        for key, value in data.items():
            try:
                weekday = int(key)
            except (TypeError, ValueError):
                continue
            clock = _normalize_clock(value)
            if 0 <= weekday <= 6 and clock:
                result[weekday] = clock
        return result
    # Старое значение — одно время на все дни служений. Плюс дни, на которые
    # уже есть расписания: день могли убрать из service_days, а расписание
    # осталось — терять для него время нельзя.
    clock = _normalize_clock(raw)
    if not clock:
        return {}
    days = set(service_days(team_id))
    with conn() as c:
        rows = c.execute(
            "SELECT DISTINCT date FROM schedules WHERE team_id = ?", (team_id,)
        ).fetchall()
    for row in rows:
        try:
            days.add(_date.fromisoformat(row["date"]).weekday())
        except ValueError:
            continue
    return {weekday: clock for weekday in days}


def service_start_for(team_id: int, iso: str) -> Optional[str]:
    try:
        weekday = _date.fromisoformat(iso).weekday()
    except ValueError:
        return None
    return service_start_times(team_id).get(weekday)


def set_service_start(team_id: int, weekday: int, hhmm: Optional[str]):
    times = service_start_times(team_id)
    if hhmm:
        times[weekday] = hhmm
    else:
        times.pop(weekday, None)
    value = json.dumps({str(k): v for k, v in sorted(times.items())}) if times else ""
    set_setting(team_id, "service_start_time", value)


# ---------- люди ----------

def add_person_by_tg_id(team_id: int, tg_id: int) -> int:
    """Завести человека по одному telegram id — имя подтянется позже."""
    with conn() as c:
        row = c.execute("SELECT id FROM people WHERE tg_id = ?", (tg_id,)).fetchone()
        if row:
            return row["id"]
        cur = c.execute(
            "INSERT INTO people (team_id, name, tg_id, created_at) VALUES (?, ?, ?, ?)",
            (team_id, f"id {tg_id}", tg_id, local_now().isoformat(timespec="seconds")),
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
            "INSERT INTO people (team_id, name, username, tg_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (team_id, first_name or f"id {tg_id}", username or None, tg_id,
             local_now().isoformat(timespec="seconds")),
        )
        return c.execute("SELECT * FROM people WHERE id = ?", (cur.lastrowid,)).fetchone()


def keyboard_sent(person_id: int) -> bool:
    with conn() as c:
        row = c.execute(
            "SELECT keyboard_sent FROM people WHERE id = ?", (person_id,)
        ).fetchone()
        return bool(row and row["keyboard_sent"])


def mark_keyboard_sent(person_id: int):
    with conn() as c:
        c.execute("UPDATE people SET keyboard_sent = 1 WHERE id = ?", (person_id,))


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


def add_person(team_id: int, name: str, username: Optional[str], skills: Iterable[tuple[str, str]]) -> int:
    username = (username or "").lstrip("@") or None
    with conn() as c:
        cur = c.execute(
            "INSERT INTO people (team_id, name, username, created_at) VALUES (?, ?, ?, ?)",
            (team_id, name, username, local_now().isoformat(timespec="seconds")),
        )
        pid = cur.lastrowid
        for role, mastery in skills:
            if mastery not in {"responsible", "trainee"}:
                raise ValueError("Неизвестный уровень навыка")
            c.execute(
                "INSERT INTO skills (person_id, role, mastery) VALUES (?, ?, ?)",
                (pid, role, mastery),
            )
        return pid


def set_skill(person_id: int, role: str, mastery: str):
    if mastery not in {"responsible", "trainee"}:
        raise ValueError("Неизвестный уровень навыка")
    with conn() as c:
        if mastery == "trainee":
            current = c.execute(
                "SELECT role FROM skills WHERE person_id = ? AND mastery = 'trainee'",
                (person_id,),
            ).fetchone()
            if current and current["role"] != role:
                raise ValueError("Человек уже обучается в другой роли")
        c.execute(
            """INSERT INTO skills (person_id, role, mastery)
               VALUES (?, ?, ?)
               ON CONFLICT(person_id, role) DO UPDATE SET mastery = excluded.mastery""",
            (person_id, role, mastery),
        )


def skill_level(person_id: int, role: str) -> Optional[str]:
    with conn() as c:
        row = c.execute(
            "SELECT mastery FROM skills WHERE person_id = ? AND role = ?",
            (person_id, role),
        ).fetchone()
        return row["mastery"] if row else None


def service_gaps(team_id: int, before_date: str) -> dict[int, int]:
    """Сколько опубликованных служений команды до before_date прошло после последнего участия.

    Серия пропусков считается по подтверждённым назначениям без ограничения глубины.
    """
    with conn() as c:
        rows = c.execute(
            """WITH last_served AS (
                   SELECT a.person_id, MAX(s.date) AS last_date
                   FROM assignments a
                   JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date < ?
                     AND a.status = 'confirmed' AND a.person_id IS NOT NULL
                   GROUP BY a.person_id
               )
               SELECT p.id, COUNT(s.id) AS missed
               FROM people p
               LEFT JOIN last_served ls ON ls.person_id = p.id
               LEFT JOIN schedules s
                 ON s.team_id = p.team_id AND s.status = 'published'
                AND s.date < ? AND s.date > COALESCE(ls.last_date, '')
               WHERE p.team_id = ? AND p.active = 1
               GROUP BY p.id""",
            (team_id, before_date, before_date, team_id),
        ).fetchall()
        return {r["id"]: r["missed"] for r in rows}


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


def skills_by_person(team_id: int) -> dict[int, set[tuple[str, str]]]:
    """Все навыки команды одним запросом: person_id -> {(role, mastery)}."""
    with conn() as c:
        rows = c.execute(
            "SELECT s.person_id, s.role, s.mastery FROM skills s "
            "JOIN people p ON p.id = s.person_id WHERE p.team_id = ?",
            (team_id,),
        ).fetchall()
    result: dict[int, set[tuple[str, str]]] = {}
    for row in rows:
        result.setdefault(row["person_id"], set()).add((row["role"], row["mastery"]))
    return result


def people_for_role(
    team_id: int, role: str, mastery: str = "responsible"
) -> list[sqlite3.Row]:
    """Активные люди команды с указанным уровнем навыка."""
    with conn() as c:
        return c.execute(
            """SELECT p.*, s.mastery
               FROM people p JOIN skills s ON s.person_id = p.id
               WHERE s.role = ? AND s.mastery = ? AND p.team_id = ? AND p.active = 1""",
            (role, mastery, team_id),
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


def save_publication(
    schedule_id: int, chat_id: Optional[str], message_id: Optional[int], snapshot: str
):
    with conn() as c:
        c.execute(
            """UPDATE schedules SET status = 'published', published_chat_id = ?,
                   published_message_id = ?, published_snapshot = ?,
                   published_version = published_version + 1
               WHERE id = ?""",
            (chat_id, message_id, snapshot, schedule_id),
        )


def set_schedule_description(schedule_id: int, description: Optional[str]):
    with conn() as c:
        c.execute("UPDATE schedules SET description = ? WHERE id = ?", (description, schedule_id))


def set_publish_notice_sent(schedule_id: int, sent: bool = True):
    with conn() as c:
        c.execute(
            "UPDATE schedules SET publish_notice_sent = ? WHERE id = ?",
            (int(sent), schedule_id),
        )


def delete_schedule(schedule_id: int):
    with conn() as c:
        c.execute("DELETE FROM polls WHERE schedule_id = ?", (schedule_id,))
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
    reserved: bool = False, kind: str = "responsible", source: str = "auto",
):
    with conn() as c:
        c.execute(
            """INSERT INTO assignments (
                   schedule_id, role, slot, person_id, status, reserved, kind, source
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(schedule_id, role, kind, slot)
               DO UPDATE SET person_id = excluded.person_id,
                             status = excluded.status,
                             reserved = excluded.reserved,
                             source = excluded.source,
                             asked_at = CASE WHEN person_id = excluded.person_id
                                 THEN asked_at ELSE NULL END,
                             reminded_at = CASE WHEN person_id = excluded.person_id
                                 THEN reminded_at ELSE NULL END,
                             remind_count = CASE WHEN person_id = excluded.person_id
                                 THEN remind_count ELSE 0 END,
                             message_id = CASE WHEN person_id = excluded.person_id
                                 THEN message_id ELSE NULL END,
                             escalated_at = CASE WHEN person_id = excluded.person_id
                                 THEN escalated_at ELSE NULL END""",
            (schedule_id, role, slot, person_id, status, int(reserved), kind, source),
        )


def next_trainee_slot(schedule_id: int, role: str) -> int:
    with conn() as c:
        return c.execute(
            "SELECT COALESCE(MAX(slot), -1) + 1 FROM assignments "
            "WHERE schedule_id = ? AND role = ? AND kind = 'trainee'",
            (schedule_id, role),
        ).fetchone()[0]


def prune_responsible_slots(schedule_id: int, roles: list[Role]):
    """Убрать назначения из слотов сверх текущего числа мест роли."""
    with conn() as c:
        for role in roles:
            c.execute(
                "DELETE FROM assignments WHERE schedule_id = ? AND role = ? "
                "AND kind = 'responsible' AND slot >= ?",
                (schedule_id, role.key, role.slots),
            )


def prune_excess_trainees(schedule_id: int, leads_by_role: dict[str, int]):
    """Убрать автоматических стажёров, оставшихся без ответственного при сокращении роли."""
    with conn() as c:
        for role_key, leads in leads_by_role.items():
            c.execute(
                "DELETE FROM assignments WHERE schedule_id = ? AND role = ? "
                "AND kind = 'trainee' AND reserved = 0 AND source = 'auto' AND slot >= ?",
                (schedule_id, role_key, leads),
            )


def set_assignment_status(assignment_id: int, status: str):
    with conn() as c:
        c.execute("UPDATE assignments SET status = ? WHERE id = ?", (status, assignment_id))


def prune_trainees(schedule_id: int, keep_confirmed: bool):
    """Убрать неподтверждённые назначения стажёров перед повторным подбором."""
    with conn() as c:
        if keep_confirmed:
            c.execute(
                "DELETE FROM assignments WHERE schedule_id = ? AND kind = 'trainee' "
                "AND reserved = 0 AND status != 'confirmed'",
                (schedule_id,),
            )
        else:
            c.execute(
                "DELETE FROM assignments WHERE schedule_id = ? AND kind = 'trainee' AND reserved = 0",
                (schedule_id,),
            )


def mark_asked(assignment_id: int, when: str, message_id: Optional[int] = None):
    with conn() as c:
        c.execute(
            """UPDATE assignments
               SET asked_at = ?, reminded_at = NULL, remind_count = 0,
                   message_id = coalesce(?, message_id), escalated_at = NULL
               WHERE id = ?""",
            (when, message_id, assignment_id),
        )


def pending_escalations(
    silent_before: str, today: str, schedule_id: Optional[int] = None
) -> list:
    with conn() as c:
        return c.execute(
            """SELECT a.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE a.status = 'pending' AND a.asked_at IS NOT NULL
                 AND a.escalated_at IS NULL AND a.asked_at < ?
                 AND s.date >= ? AND p.active = 1 AND p.tg_id IS NOT NULL
                 AND (? IS NULL OR a.schedule_id = ?)
               ORDER BY s.date, a.role, a.slot""",
            (silent_before, today, schedule_id, schedule_id),
        ).fetchall()


def mark_escalated(assignment_id: int, when: str):
    with conn() as c:
        c.execute("UPDATE assignments SET escalated_at = ? WHERE id = ?", (when, assignment_id))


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
            """SELECT a.*, s.team_id, s.date, p.name, p.username, p.tg_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               LEFT JOIN people p ON p.id = a.person_id
               WHERE a.schedule_id = ? ORDER BY a.role, a.slot, a.kind""",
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


def monthly_stats(team_id: int, first: str, last: str) -> dict:
    """Итоги команды за период для месячного отчёта: служения, подтверждённые
    места, вакансии, отказы и люди без служений."""
    with conn() as c:
        schedules = c.execute(
            "SELECT COUNT(*) AS n FROM schedules "
            "WHERE team_id = ? AND date BETWEEN ? AND ?",
            (team_id, first, last),
        ).fetchone()["n"]
        served = c.execute(
            """SELECT a.person_id, p.name, COUNT(*) AS n
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ?
                 AND a.status = 'confirmed' AND a.person_id IS NOT NULL
               GROUP BY a.person_id
               ORDER BY n DESC, p.name""",
            (team_id, first, last),
        ).fetchall()
        declined = c.execute(
            """SELECT d.person_id, p.name, COUNT(*) AS n
               FROM declines d
               JOIN schedules s ON s.id = d.schedule_id
               JOIN people p ON p.id = d.person_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ?
               GROUP BY d.person_id
               ORDER BY n DESC, p.name""",
            (team_id, first, last),
        ).fetchall()
        vacant = c.execute(
            """SELECT COUNT(*) AS n
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ?
                 AND a.status = 'vacant'""",
            (team_id, first, last),
        ).fetchone()["n"]
        active = c.execute(
            "SELECT id, name FROM people WHERE team_id = ? AND active = 1 ORDER BY name",
            (team_id,),
        ).fetchall()
        checklists = c.execute(
            """SELECT c.id AS checklist_id, s.id AS schedule_id,
                      (SELECT COUNT(*) FROM checklist_items i
                        WHERE i.checklist_id = c.id AND i.archived = 0) AS total,
                      (SELECT COUNT(*) FROM checklist_items i
                        WHERE i.checklist_id = c.id AND i.archived = 0
                          AND EXISTS (SELECT 1 FROM checklist_marks m
                                      WHERE m.item_id = i.id
                                        AND m.schedule_id = s.id)) AS marked,
                      (SELECT COUNT(*) FROM checklist_items i
                        JOIN checklist_marks m
                          ON m.item_id = i.id AND m.schedule_id = s.id
                        WHERE i.checklist_id = c.id AND i.archived = 0
                          AND m.status = 'issue') AS issues
               FROM checklists c
               JOIN schedules s
                 ON s.team_id = c.team_id AND s.date BETWEEN ? AND ?
               WHERE c.team_id = ?
                 AND EXISTS (SELECT 1 FROM checklist_sends cs
                             WHERE cs.checklist_id = c.id
                               AND cs.schedule_id = s.id AND cs.failed = 0)""",
            (first, last, team_id),
        ).fetchall()
    served_ids = {r["person_id"] for r in served}
    return {
        "schedules": schedules,
        "served": served,
        "declined": declined,
        "vacant": vacant,
        "unserved": [r["name"] for r in active if r["id"] not in served_ids],
        "checklist_sent": len(checklists),
        "checklist_closed": sum(
            1 for r in checklists if r["marked"] >= r["total"]
        ),
        "checklist_issues": sum(1 for r in checklists if r["issues"]),
    }


def defer_question(assignment_id: int, person_id: int):
    with conn() as c:
        c.execute("INSERT OR REPLACE INTO deferred_questions VALUES (?, ?)",
                  (assignment_id, person_id))


def deferred_questions() -> list:
    with conn() as c:
        return c.execute("SELECT * FROM deferred_questions").fetchall()


def forget_deferred_question(assignment_id: int):
    with conn() as c:
        c.execute("DELETE FROM deferred_questions WHERE assignment_id = ?", (assignment_id,))


# ---------- вопросы всем желающим ----------

def create_poll(
    schedule_id: int, role: str, person_id: int, kind: str = "responsible",
    assignment_id: Optional[int] = None,
) -> int:
    with conn() as c:
        cur = c.execute(
            """INSERT INTO polls (schedule_id, role, person_id, kind, assignment_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (schedule_id, role, person_id, kind, assignment_id,
             local_now().isoformat(timespec="seconds")),
        )
        return cur.lastrowid


def poll_for(
    schedule_id: int, role: str, person_id: int, kind: Optional[str] = None
) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.schedule_id = ? AND q.role = ? AND q.person_id = ?
                 AND (? IS NULL OR q.kind = ?)""",
            (schedule_id, role, person_id, kind, kind),
        ).fetchone()


def get_poll(poll_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.id = ?""",
            (poll_id,),
        ).fetchone()


def polls_of_schedule(schedule_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.schedule_id = ? ORDER BY q.role, q.id""",
            (schedule_id,),
        ).fetchall()


def pending_polls_for_role(
    schedule_id: int, role: str, kind: Optional[str] = None
) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.schedule_id = ? AND q.role = ? AND q.status = 'pending'
                 AND (? IS NULL OR q.kind = ?)""",
            (schedule_id, role, kind, kind),
        ).fetchall()


def unsent_polls(today: str) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.status = 'pending' AND q.message_id IS NULL
                 AND s.date >= ?""",
            (today,),
        ).fetchall()


def reopen_poll(poll_id: int, assignment_id: int):
    with conn() as c:
        c.execute(
            """UPDATE polls
               SET status = 'pending', message_id = NULL, reminder_message_id = NULL,
                   assignment_id = ?,
                   created_at = ?, reminded_at = NULL, remind_count = 0
               WHERE id = ?""",
            (assignment_id, local_now().isoformat(timespec="seconds"), poll_id),
        )


def set_poll_message(poll_id: int, message_id: int):
    with conn() as c:
        c.execute("UPDATE polls SET message_id = ? WHERE id = ?", (message_id, poll_id))


def set_poll_status(poll_id: int, status: str):
    with conn() as c:
        c.execute("UPDATE polls SET status = ? WHERE id = ?", (status, poll_id))


def upcoming_polls_for_person(person_id: int, today: str) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.person_id = ? AND q.status = 'pending' AND s.date >= ?
               ORDER BY s.date, q.role""",
            (person_id, today),
        ).fetchall()


def pending_poll_keys() -> set:
    """(schedule_id, role, kind, person_id) вопросов, которые ещё ждут ответа."""
    with conn() as c:
        rows = c.execute(
            "SELECT schedule_id, role, kind, person_id FROM polls WHERE status = 'pending'"
        ).fetchall()
        return {(r["schedule_id"], r["role"], r["kind"], r["person_id"]) for r in rows}


def pending_poll_reminders(now_iso: str, silent_before: str, today: str, max_count: int) -> list:
    with conn() as c:
        return c.execute(
            """SELECT q.*, s.date, s.team_id, p.name, p.username, p.tg_id
               FROM polls q
               JOIN schedules s ON s.id = q.schedule_id
               JOIN people p ON p.id = q.person_id
               WHERE q.status = 'pending'
                 AND q.message_id IS NOT NULL
                 AND p.tg_id IS NOT NULL
                 AND p.active = 1
                 AND s.date >= ?
                 AND coalesce(q.reminded_at, q.created_at) < ?
                 AND q.remind_count < ?
               ORDER BY s.date, q.role""",
            (today, silent_before, max_count),
        ).fetchall()


def mark_poll_reminded(poll_id: int, when: str, message_id: Optional[int] = None):
    with conn() as c:
        c.execute(
            """UPDATE polls
               SET reminded_at = ?, remind_count = remind_count + 1,
                   reminder_message_id = coalesce(?, reminder_message_id)
               WHERE id = ?""",
            (when, message_id, poll_id),
        )


# ---------- чек-листы ----------

def add_checklist(team_id: int, role: Optional[str], title: str) -> int:
    with conn() as c:
        c.execute(
            "INSERT INTO checklists (team_id, role, title, created_at) VALUES (?, ?, ?, ?)",
            (team_id, role, title, local_now().isoformat(timespec="seconds")),
        )
        return c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def get_checklist(checklist_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute("SELECT * FROM checklists WHERE id = ?", (checklist_id,)).fetchone()


def checklists_for_team(team_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM checklists WHERE team_id = ? ORDER BY role IS NULL, role, id",
            (team_id,),
        ).fetchall()


def checklists_for_role(team_id: int, role: str) -> list[sqlite3.Row]:
    """Чек-листы, которые видит человек на этой роли: её собственные и общекомандные."""
    with conn() as c:
        return c.execute(
            """SELECT * FROM checklists
               WHERE team_id = ? AND (role IS NULL OR role = ?)
               ORDER BY role IS NULL, id""",
            (team_id, role),
        ).fetchall()


def has_checklists(team_id: int, role: str) -> bool:
    with conn() as c:
        return bool(c.execute(
            "SELECT 1 FROM checklists WHERE team_id = ? AND (role IS NULL OR role = ?) LIMIT 1",
            (team_id, role),
        ).fetchone())


def delete_checklist(checklist_id: int):
    with conn() as c:
        c.execute("DELETE FROM checklists WHERE id = ?", (checklist_id,))


def add_checklist_item(checklist_id: int, text: str) -> int:
    with conn() as c:
        order = c.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM checklist_items "
            "WHERE checklist_id = ? AND archived = 0",
            (checklist_id,),
        ).fetchone()["n"]
        c.execute(
            "INSERT INTO checklist_items (checklist_id, text, sort_order) VALUES (?, ?, ?)",
            (checklist_id, text, order),
        )
        return c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def get_checklist_item(item_id: int) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
        ).fetchone()


def update_checklist_item(item_id: int, text: str):
    with conn() as c:
        c.execute("UPDATE checklist_items SET text = ? WHERE id = ?", (text, item_id))


def delete_checklist_item(item_id: int):
    """Убрать пункт из работы, сохранив его отметки в истории."""
    with conn() as c:
        c.execute(
            "UPDATE checklist_items SET archived = 1 WHERE id = ?", (item_id,)
        )


def checklist_state(
    checklist_id: int, schedule_id: Optional[int], include_archived: bool = False
) -> list[sqlite3.Row]:
    """Пункты чек-листа и их отметки на конкретную дату (schedule_id может быть None).

    include_archived — показать удалённые пункты, у которых есть отметка на эту дату:
    так прошлые даты не теряют историю."""
    archived = (
        "(i.archived = 0 OR m.item_id IS NOT NULL)" if include_archived
        else "i.archived = 0"
    )
    with conn() as c:
        return c.execute(
            f"""SELECT i.id, i.text, i.sort_order, i.archived,
                       m.status, m.tg_id, m.updated_at, p.name AS marker
               FROM checklist_items i
               LEFT JOIN checklist_marks m
                      ON m.item_id = i.id AND m.schedule_id = ?
               LEFT JOIN people p ON p.tg_id = m.tg_id
               WHERE i.checklist_id = ? AND {archived}
               ORDER BY i.sort_order, i.id""",
            (schedule_id, checklist_id),
        ).fetchall()


def move_checklist_item(item_id: int, delta: int) -> bool:
    """Сдвинуть активный пункт на delta позиций; порядок перенумеровывается."""
    with conn() as c:
        item = c.execute(
            "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
        ).fetchone()
        if not item or item["archived"]:
            return False
        ids = [
            r["id"] for r in c.execute(
                "SELECT id FROM checklist_items "
                "WHERE checklist_id = ? AND archived = 0 "
                "ORDER BY sort_order, id",
                (item["checklist_id"],),
            )
        ]
        try:
            index = ids.index(item_id)
        except ValueError:
            return False
        target = index + delta
        if target < 0 or target >= len(ids):
            return False
        ids[index], ids[target] = ids[target], ids[index]
        for order, iid in enumerate(ids):
            c.execute(
                "UPDATE checklist_items SET sort_order = ? WHERE id = ?",
                (order, iid),
            )
        return True


def copy_checklist(checklist_id: int, role: Optional[str]) -> Optional[int]:
    """Копия чек-листа с активными пунктами, но без правила отправки и отметок."""
    with conn() as c:
        src = c.execute(
            "SELECT * FROM checklists WHERE id = ?", (checklist_id,)
        ).fetchone()
        if not src:
            return None
        title = (src["title"] + " (копия)")[:80]
        c.execute(
            "INSERT INTO checklists (team_id, role, title, created_at) "
            "VALUES (?, ?, ?, ?)",
            (src["team_id"], role, title,
             local_now().isoformat(timespec="seconds")),
        )
        new_id = c.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        items = c.execute(
            "SELECT text, sort_order FROM checklist_items "
            "WHERE checklist_id = ? AND archived = 0 ORDER BY sort_order, id",
            (checklist_id,),
        ).fetchall()
        for item in items:
            c.execute(
                "INSERT INTO checklist_items (checklist_id, text, sort_order) "
                "VALUES (?, ?, ?)",
                (new_id, item["text"], item["sort_order"]),
            )
        return new_id


def checklist_schedule_dates(
    checklist_id: int, role: Optional[str], date_from: str, date_to: str
) -> list[sqlite3.Row]:
    """Даты, где чек-лист уместно открыть: на роли кто-то стоял или есть отметки."""
    with conn() as c:
        return c.execute(
            """SELECT DISTINCT s.* FROM schedules s
               WHERE s.team_id = (SELECT team_id FROM checklists WHERE id = ?)
                 AND s.date BETWEEN ? AND ?
                 AND (
                   EXISTS (SELECT 1 FROM assignments a
                           WHERE a.schedule_id = s.id AND a.person_id IS NOT NULL
                             AND (? IS NULL OR a.role = ?))
                   OR EXISTS (SELECT 1 FROM checklist_marks m
                              JOIN checklist_items i ON i.id = m.item_id
                              WHERE m.schedule_id = s.id AND i.checklist_id = ?)
                   OR EXISTS (SELECT 1 FROM checklist_sends cs
                              WHERE cs.schedule_id = s.id
                                AND cs.checklist_id = ?)
                 )
               ORDER BY s.date""",
            (checklist_id, date_from, date_to, role, role,
             checklist_id, checklist_id),
        ).fetchall()


def set_checklist_mark(item_id: int, schedule_id: int, status: str, tg_id: int):
    with conn() as c:
        c.execute(
            """INSERT INTO checklist_marks (item_id, schedule_id, status, tg_id, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(item_id, schedule_id)
               DO UPDATE SET status = excluded.status,
                             tg_id = excluded.tg_id,
                             updated_at = excluded.updated_at""",
            (item_id, schedule_id, status, tg_id,
             local_now().isoformat(timespec="seconds")),
        )


def clear_checklist_mark(item_id: int, schedule_id: int):
    with conn() as c:
        c.execute(
            "DELETE FROM checklist_marks WHERE item_id = ? AND schedule_id = ?",
            (item_id, schedule_id),
        )


def set_checklist_time(checklist_id: int, send_time: Optional[str]):
    with conn() as c:
        c.execute(
            "UPDATE checklists SET send_time = ?, send_before = NULL WHERE id = ?",
            (send_time, checklist_id),
        )


def set_checklist_before(checklist_id: int, minutes: Optional[int]):
    with conn() as c:
        c.execute(
            "UPDATE checklists SET send_time = NULL, send_before = ? WHERE id = ?",
            (minutes, checklist_id),
        )


def set_checklist_weekdays(checklist_id: int, days: Optional[set]):
    """Пустой набор или все семь дней — значит «каждый день» (NULL)."""
    value = (
        ",".join(str(d) for d in sorted(days))
        if days and len(days) < 7 else None
    )
    with conn() as c:
        c.execute(
            "UPDATE checklists SET weekdays = ? WHERE id = ?",
            (value, checklist_id),
        )


def checklist_weekdays(checklist) -> set[int]:
    try:
        raw = checklist["weekdays"]
    except (KeyError, IndexError):
        raw = None
    if not raw:
        return set(range(7))
    days = {
        int(part) for part in str(raw).split(",")
        if part.isdigit() and 0 <= int(part) <= 6
    }
    return days or set(range(7))


def pending_checklist_sends(today: str) -> list[sqlite3.Row]:
    """Сегодняшние служения (pending/confirmed) и чек-листы с правилом отправки,
    которые человек ещё не получал на эту дату. Время отправки вычисляет bot:
    правило бывает «в ЧЧ:ММ» или «за N минут до начала служения» (настройка команды)."""
    with conn() as c:
        return c.execute(
            """SELECT c.id AS checklist_id, c.team_id, c.role AS checklist_role,
                      c.title, c.send_time, c.send_before, c.weekdays,
                      s.id AS schedule_id, s.date,
                      a.id AS assignment_id, a.role AS assignment_role, a.slot,
                      p.name, p.tg_id
               FROM checklists c
               JOIN schedules s ON s.team_id = c.team_id AND s.date = ?
               JOIN assignments a ON a.schedule_id = s.id
               JOIN people p ON p.id = a.person_id
               LEFT JOIN checklist_sends cs
                      ON cs.checklist_id = c.id
                     AND cs.schedule_id = s.id
                     AND cs.tg_id = p.tg_id
               WHERE (c.send_time IS NOT NULL OR c.send_before IS NOT NULL)
                 AND (c.role IS NULL OR c.role = a.role)
                 AND a.status IN ('pending', 'confirmed')
                 AND a.person_id IS NOT NULL
                 AND p.tg_id IS NOT NULL AND p.active = 1
                 AND cs.checklist_id IS NULL
               ORDER BY c.id, a.role, a.slot""",
            (today,),
        ).fetchall()


def checklist_control_rows(today: str) -> list[sqlite3.Row]:
    """Отправленные сегодня чек-листы с прогрессом отметок по каждому
    ответственному. Нужны, чтобы напомнить о незакрытых пунктах и позвать
    куратора, если к началу служения чек-лист так и не закрыт."""
    with conn() as c:
        return c.execute(
            """SELECT c.id AS checklist_id, c.team_id, c.role AS checklist_role,
                      c.title, c.weekdays, s.id AS schedule_id, s.date,
                      a.id AS assignment_id, a.role AS assignment_role, a.slot,
                      p.name, p.tg_id,
                      cs.sent_at, cs.reminded_at, cs.escalated_at, cs.reported_at,
                      (SELECT COUNT(*) FROM checklist_items i
                        WHERE i.checklist_id = c.id AND i.archived = 0) AS total,
                      (SELECT COUNT(*) FROM checklist_items i
                        WHERE i.checklist_id = c.id AND i.archived = 0
                          AND EXISTS (SELECT 1 FROM checklist_marks m
                                      WHERE m.item_id = i.id AND m.schedule_id = s.id))
                        AS marked,
                      (SELECT COUNT(*) FROM checklist_items i
                        JOIN checklist_marks m
                          ON m.item_id = i.id AND m.schedule_id = s.id
                        WHERE i.checklist_id = c.id AND i.archived = 0
                          AND m.status = 'issue') AS issues
               FROM checklists c
               JOIN schedules s ON s.team_id = c.team_id AND s.date = ?
               JOIN assignments a ON a.schedule_id = s.id
               JOIN people p ON p.id = a.person_id
               JOIN checklist_sends cs
                 ON cs.checklist_id = c.id
                AND cs.schedule_id = s.id
                AND cs.tg_id = p.tg_id
                AND cs.failed = 0
               WHERE (c.role IS NULL OR c.role = a.role)
                 AND a.status IN ('pending', 'confirmed')
                 AND a.person_id IS NOT NULL
                 AND p.tg_id IS NOT NULL AND p.active = 1
               ORDER BY c.id, a.role, a.slot""",
            (today,),
        ).fetchall()


def mark_checklist_sent(
    checklist_id: int, schedule_id: int, tg_id: int, when: Optional[str] = None
):
    with conn() as c:
        c.execute(
            """INSERT INTO checklist_sends
                   (checklist_id, schedule_id, tg_id, sent_at, failed)
               VALUES (?, ?, ?, ?, 0)
               ON CONFLICT(checklist_id, schedule_id, tg_id)
               DO UPDATE SET sent_at = excluded.sent_at, failed = 0,
                             failure_notified_at = NULL""",
            (checklist_id, schedule_id, tg_id,
             when or local_now().isoformat(timespec="seconds")),
        )


def mark_checklist_failed(checklist_id: int, schedule_id: int, tg_id: int):
    """Сдались после нескольких попыток: не повторяем и после рестарта."""
    with conn() as c:
        c.execute(
            """INSERT INTO checklist_sends
                   (checklist_id, schedule_id, tg_id, sent_at, failed)
               VALUES (?, ?, ?, ?, 1)
               ON CONFLICT(checklist_id, schedule_id, tg_id)
               DO UPDATE SET sent_at = excluded.sent_at, failed = 1""",
            (checklist_id, schedule_id, tg_id,
             local_now().isoformat(timespec="seconds")),
        )


def claim_checklist_failure(checklist_id: int, schedule_id: int, tg_id: int) -> bool:
    """True ровно один раз: куратор уже предупреждён об этом отказе."""
    with conn() as c:
        cur = c.execute(
            """UPDATE checklist_sends SET failure_notified_at = ?
               WHERE checklist_id = ? AND schedule_id = ? AND tg_id = ?
                 AND failure_notified_at IS NULL""",
            (local_now().isoformat(timespec="seconds"),
             checklist_id, schedule_id, tg_id),
        )
        return cur.rowcount > 0


def release_checklist_failure(checklist_id: int, schedule_id: int, tg_id: int):
    """Уведомление не доставлено — вернуть попытку на следующий проход."""
    with conn() as c:
        c.execute(
            """UPDATE checklist_sends SET failure_notified_at = NULL
               WHERE checklist_id = ? AND schedule_id = ? AND tg_id = ?""",
            (checklist_id, schedule_id, tg_id),
        )


def failed_checklist_sends(today: str) -> list[sqlite3.Row]:
    """Неудачные отправки, о которых куратор ещё не предупреждён (сегодня и вчера)."""
    with conn() as c:
        return c.execute(
            """SELECT c.id AS checklist_id, c.team_id, c.role AS checklist_role,
                      c.title, s.id AS schedule_id, s.date,
                      COALESCE(MIN(a.id), 0) AS assignment_id,
                      p.name, p.tg_id
               FROM checklist_sends cs
               JOIN checklists c ON c.id = cs.checklist_id
               JOIN schedules s ON s.id = cs.schedule_id AND s.team_id = c.team_id
               JOIN people p ON p.tg_id = cs.tg_id
               LEFT JOIN assignments a
                      ON a.schedule_id = s.id AND a.person_id = p.id
                     AND (c.role IS NULL OR a.role = c.role)
                     AND a.status IN ('pending', 'confirmed')
               WHERE s.date IN (?, date(?, '-1 day'))
                 AND cs.failed = 1 AND cs.failure_notified_at IS NULL
               GROUP BY cs.checklist_id, cs.schedule_id, cs.tg_id
               ORDER BY c.id, s.date, cs.tg_id""",
            (today, today),
        ).fetchall()


def checklist_recipients(checklist_id: int, iso: str) -> list[sqlite3.Row]:
    """Кому отправлять чек-лист на дату вручную: все ответственные по его роли."""
    with conn() as c:
        return c.execute(
            """SELECT c.id AS checklist_id, c.team_id, c.role AS checklist_role,
                      c.title, s.id AS schedule_id, s.date,
                      a.id AS assignment_id, a.role AS assignment_role,
                      p.name, p.tg_id
               FROM checklists c
               JOIN schedules s ON s.team_id = c.team_id AND s.date = ?
               JOIN assignments a ON a.schedule_id = s.id
               JOIN people p ON p.id = a.person_id
               WHERE c.id = ?
                 AND (c.role IS NULL OR c.role = a.role)
                 AND a.status IN ('pending', 'confirmed')
                 AND a.person_id IS NOT NULL
                 AND p.tg_id IS NOT NULL AND p.active = 1
               ORDER BY a.role, a.slot""",
            (iso, checklist_id),
        ).fetchall()


def checklist_issue_count(checklist_id: int, schedule_id: int) -> int:
    with conn() as c:
        return c.execute(
            """SELECT COUNT(*) AS n
               FROM checklist_items i
               JOIN checklist_marks m
                 ON m.item_id = i.id AND m.schedule_id = ?
               WHERE i.checklist_id = ? AND i.archived = 0
                 AND m.status = 'issue'""",
            (schedule_id, checklist_id),
        ).fetchone()["n"]


def mark_checklist_reminded(checklist_id: int, schedule_id: int, tg_id: int):
    with conn() as c:
        c.execute(
            """UPDATE checklist_sends SET reminded_at = ?
               WHERE checklist_id = ? AND schedule_id = ? AND tg_id = ?""",
            (local_now().isoformat(timespec="seconds"),
             checklist_id, schedule_id, tg_id),
        )


def mark_checklist_escalated(checklist_id: int, schedule_id: int):
    """Один сигнал куратору на чек-лист и дату, сколько бы людей его ни получили."""
    with conn() as c:
        c.execute(
            """UPDATE checklist_sends SET escalated_at = ?
               WHERE checklist_id = ? AND schedule_id = ? AND escalated_at IS NULL""",
            (local_now().isoformat(timespec="seconds"), checklist_id, schedule_id),
        )


def mark_checklist_reported(checklist_id: int, schedule_id: int):
    """Итог по чек-листу и дате отправлен один раз."""
    with conn() as c:
        c.execute(
            """UPDATE checklist_sends SET reported_at = ?
               WHERE checklist_id = ? AND schedule_id = ? AND reported_at IS NULL""",
            (local_now().isoformat(timespec="seconds"),
             checklist_id, schedule_id),
        )


def upcoming_assignments_for_tg(tg_id: int, today: str) -> list[sqlite3.Row]:
    """Будущие служения человека с признаком, есть ли по ним чек-листы."""
    with conn() as c:
        return c.execute(
            """SELECT a.id, a.role, a.status, s.date, s.team_id,
                      EXISTS (SELECT 1 FROM checklists c
                              WHERE c.team_id = s.team_id
                                AND (c.role IS NULL OR c.role = a.role)) AS has_checklists
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE p.tg_id = ? AND s.date >= ?
                 AND a.status IN ('pending', 'confirmed')
               ORDER BY s.date, a.role""",
            (tg_id, today),
        ).fetchall()
