"""Слой работы с SQLite: команды, роли, люди, расписания, назначения.

Бот мультикомандный: у каждой команды свой ростер людей, свой набор ролей
служения и свои настройки автопилота/публикации. `team_id` — сквозной ключ
почти везде. Человек (`people.tg_id`) состоит ровно в одной команде.
"""
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date as _date, datetime as _datetime, time as _time
from typing import Iterable, Optional

from config import DB_PATH, DEFAULT_ROLES, Role
from notifications import local_now

log = logging.getLogger("media_bot.db")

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
    combine    INTEGER NOT NULL DEFAULT 0,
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
    max_user_id TEXT,                    -- подтверждённый аккаунт MAX (не ищется по имени/нику)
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

CREATE TABLE IF NOT EXISTS published_posts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    platform    TEXT NOT NULL,                -- tg | max
    chat_id     TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    thread_id   TEXT,
    UNIQUE (platform, chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_published_posts_schedule ON published_posts(schedule_id);
"""



@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


@contextmanager
def _rebuild_conn():
    """Одна транзакция для пересборки таблиц: DDL в SQLite откатывается вместе с DML.

    PRAGMA foreign_keys и legacy_alter_table переключаются только до BEGIN.
    """
    c = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    c.row_factory = sqlite3.Row
    try:
        c.execute("PRAGMA foreign_keys = OFF")
        c.execute("PRAGMA legacy_alter_table = ON")
        c.execute("PRAGMA busy_timeout = 15000")
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
    finally:
        c.close()


def init():
    with conn() as c:
        c.execute("PRAGMA journal_mode = WAL")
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
        if "max_user_id" not in people_cols:
            c.execute("ALTER TABLE people ADD COLUMN max_user_id TEXT")
        skill_cols = {r["name"] for r in c.execute("PRAGMA table_info(skills)")}
        if "mastery" not in skill_cols:
            c.execute(
                "ALTER TABLE skills ADD COLUMN mastery TEXT NOT NULL DEFAULT 'responsible'"
            )
        c.execute(
            "DELETE FROM skills WHERE mastery = 'trainee' AND rowid NOT IN "
            "(SELECT MIN(rowid) FROM skills WHERE mastery = 'trainee' GROUP BY person_id)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_trainee_role "
            "ON skills(person_id) WHERE mastery = 'trainee'"
        )
        poll_cols = {r["name"] for r in c.execute("PRAGMA table_info(polls)")}
        if "kind" not in poll_cols:
            c.execute(
                "ALTER TABLE polls ADD COLUMN kind TEXT NOT NULL DEFAULT 'responsible'"
            )
        if "assignment_id" not in poll_cols:
            c.execute("ALTER TABLE polls ADD COLUMN assignment_id INTEGER")
        role_cols = {r["name"] for r in c.execute("PRAGMA table_info(roles)")}
        if "combine" not in role_cols:
            c.execute("ALTER TABLE roles ADD COLUMN combine INTEGER NOT NULL DEFAULT 0")
    _migrate_to_teams()
    _ensure_people_team_fk()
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
            ("sheet_chat_id", "TEXT"),
            ("sheet_message_id", "INTEGER"),
        ):
            if column not in schedule_cols:
                c.execute(f"ALTER TABLE schedules ADD COLUMN {column} {definition}")
    if "kind" in schedule_cols:
        _migrate_legacy_service_kinds()
    with conn() as c:
        row = c.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'schedules'"
        ).fetchone()
        schedule_sql = "".join((row["sql"] or "").split()) if row else ""
    if "UNIQUE(team_id,date)" not in schedule_sql or "kind" in schedule_cols:
        _rebuild_schedules()
    _recover_interrupted_rebuilds()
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
    _seed_special_roles_once()
    _normalize_legacy_kinds()
    _migrate_group_publish_settings()
    with conn() as c:
        c.execute("CREATE INDEX IF NOT EXISTS idx_people_team ON people(team_id)")
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_people_max_user_id "
            "ON people(max_user_id) WHERE max_user_id IS NOT NULL"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_schedules_team_date ON schedules(team_id, date)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_assignments_pending_reminders "
            "ON assignments(remind_count, asked_at) WHERE status = 'pending' AND asked_at IS NOT NULL"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_assignments_pending_escalations "
            "ON assignments(asked_at, schedule_id) "
            "WHERE status = 'pending' AND escalated_at IS NULL"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_polls_pending "
            "ON polls(schedule_id, role, remind_count) WHERE status = 'pending'"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_polls_pending_reminders "
            "ON polls(created_at) WHERE status = 'pending'"
        )
        c.execute(
            "DELETE FROM mirror_map WHERE rowid NOT IN "
            "(SELECT MIN(rowid) FROM mirror_map GROUP BY target, target_id)"
        )
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_mirror_unique "
            "ON mirror_map(target, target_id)"
        )
        duplicate_groups = c.execute(
            "SELECT group_chat_id FROM teams WHERE group_chat_id IS NOT NULL "
            "GROUP BY group_chat_id HAVING COUNT(*) > 1"
        ).fetchall()
        for duplicate in duplicate_groups:
            chat_id = duplicate["group_chat_id"]
            owners = c.execute(
                "SELECT id FROM teams WHERE group_chat_id = ? ORDER BY id", (chat_id,)
            ).fetchall()
            for owner in owners[1:]:
                c.execute(
                    "INSERT OR IGNORE INTO settings (team_id, key, value) "
                    "SELECT id, 'migration_group_chat_id', ? FROM teams WHERE id = ?",
                    (str(chat_id), owner["id"]),
                )
                c.execute(
                    "INSERT OR IGNORE INTO settings (team_id, key, value) "
                    "SELECT id, 'migration_group_chat_title', group_chat_title FROM teams "
                    "WHERE id = ? AND group_chat_title IS NOT NULL",
                    (owner["id"],),
                )
                c.execute(
                    "UPDATE teams SET group_chat_id = NULL, group_chat_title = NULL WHERE id = ?",
                    (owner["id"],),
                )
                log.warning("дубль группы команды %s отключён; прежняя привязка сохранена в settings", owner["id"])
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_teams_group_unique "
            "ON teams(group_chat_id) WHERE group_chat_id IS NOT NULL"
        )
        c.execute(
            """INSERT OR IGNORE INTO published_posts
                   (schedule_id, platform, chat_id, message_id, thread_id)
               SELECT s.id, 'tg', s.published_chat_id, CAST(s.published_message_id AS TEXT),
                      NULLIF(t.value, '')
               FROM schedules s
               LEFT JOIN settings t ON t.team_id = s.team_id AND t.key = 'publish_thread_id'
               WHERE s.status = 'published' AND s.published_chat_id IS NOT NULL
                 AND s.published_message_id IS NOT NULL"""
        )
    _ensure_db_permissions()


def _ensure_db_permissions():
    if os.name != "posix" or not DB_PATH or DB_PATH == ":memory:":
        return
    for path in (DB_PATH, f"{DB_PATH}-wal", f"{DB_PATH}-shm"):
        if not os.path.exists(path):
            continue
        try:
            os.chmod(path, 0o600)
        except OSError as e:
            log.warning("не удалось выставить права 0600 для %s: %s", path, e)


def _recover_interrupted_rebuilds():
    """Восстановить строки из *_old, если старая версия миграции прервалась посередине.

    insert_cols и select_cols формируются в одном порядке строго парами (никакого
    смещения индексов), team_id проставляется явно — строки NOT NULL не пропадают
    через OR IGNORE. Таблица *_old удаляется только после успешного переноса.
    """
    tables = ("schedules", "assignments", "polls", "settings", "declines")
    recovered = False
    with _rebuild_conn() as c:
        existing = {
            r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        for name in tables:
            old_name = f"{name}_old"
            if old_name not in existing or name not in existing:
                continue
            old_cols = [r["name"] for r in c.execute(f"PRAGMA table_info({old_name})")]
            new_cols = [r["name"] for r in c.execute(f"PRAGMA table_info({name})")]
            insert_cols = [col for col in old_cols if col in new_cols]
            select_exprs = list(insert_cols)
            if "team_id" in new_cols and "team_id" not in insert_cols:
                team_id = _ensure_default_team(c)
                insert_cols.insert(0, "team_id")
                select_exprs.insert(0, str(team_id))
            if insert_cols:
                c.execute(
                    f"INSERT OR IGNORE INTO {name} ({', '.join(insert_cols)}) "
                    f"SELECT {', '.join(select_exprs)} FROM {old_name}"
                )
            c.execute(f"DROP TABLE {old_name}")
            recovered = True
    if recovered:
        _check_foreign_keys()






def _convert_kind_rows(c, team_id: Optional[int], role_key: Optional[str], from_kind: str, to_kind: str):
    """Переводит строки kind from_kind -> to_kind без потери людей и конфликтов UNIQUE (slot сдвигается при занятости)."""
    cond_a = ["a.kind = ?"]
    params_a = [from_kind]
    cond_p = ["p.kind = ?"]
    params_p = [from_kind]
    if team_id is not None:
        cond_a.append("s.team_id = ?")
        params_a.append(team_id)
        cond_p.append("s.team_id = ?")
        params_p.append(team_id)
    if role_key is not None:
        cond_a.append("a.role = ?")
        params_a.append(role_key)
        cond_p.append("p.role = ?")
        params_p.append(role_key)
    rows = c.execute(
        f"""SELECT a.id, a.schedule_id, a.role, a.slot FROM assignments a
            JOIN schedules s ON s.id = a.schedule_id
            WHERE {' AND '.join(cond_a)} ORDER BY a.reserved DESC, a.id""",
        tuple(params_a),
    ).fetchall()
    for r in rows:
        slot = r["slot"]
        while c.execute(
            "SELECT 1 FROM assignments WHERE schedule_id = ? AND role = ? AND kind = ? AND slot = ? AND id != ?",
            (r["schedule_id"], r["role"], to_kind, slot, r["id"]),
        ).fetchone():
            slot += 1
        c.execute("UPDATE assignments SET kind = ?, slot = ? WHERE id = ?", (to_kind, slot, r["id"]))
    poll_rows = c.execute(
        f"""SELECT p.id FROM polls p JOIN schedules s ON s.id = p.schedule_id
            WHERE {' AND '.join(cond_p)}""",
        tuple(params_p),
    ).fetchall()
    converted_ids = []
    for pr in poll_rows:
        cur = c.execute("UPDATE OR IGNORE polls SET kind = ? WHERE id = ?", (to_kind, pr["id"]))
        c.execute("DELETE FROM polls WHERE id = ? AND kind = ?", (pr["id"], from_kind))
        if cur.rowcount:
            converted_ids.append(pr["id"])
    for poll_id in converted_ids:
        c.execute(
            """UPDATE polls SET assignment_id = COALESCE((
                   SELECT a.id FROM assignments a
                   WHERE a.schedule_id = polls.schedule_id AND a.role = polls.role
                     AND a.kind = ? AND a.person_id = polls.person_id
                   ORDER BY a.slot LIMIT 1
               ), assignment_id)
               WHERE id = ?""",
            (to_kind, poll_id),
        )


def _normalize_legacy_kinds():
    with conn() as c:
        _convert_kind_rows(c, None, None, "clean", "responsible")


def published_schedule_ids_for_role(team_id: int, role_key: str) -> list[int]:
    with conn() as c:
        rows = c.execute(
            """SELECT DISTINCT a.schedule_id AS sid FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               WHERE s.team_id = ? AND s.status = 'published' AND a.role = ?""",
            (team_id, role_key),
        ).fetchall()
        return [r["sid"] for r in rows]



def _seed_special_roles_once():
    """Однократный перенос исторической роли worship для старых баз; удалённую не воскрешает."""
    worship = next((r for r in DEFAULT_ROLES if r.key == "worship"), None)
    if not worship:
        return
    with conn() as c:
        if c.execute("SELECT 1 FROM app_settings WHERE key = 'worship_seeded_v1'").fetchone():
            return
        for team in c.execute("SELECT id FROM teams").fetchall():
            team_id = team["id"]
            exists = c.execute(
                "SELECT 1 FROM roles WHERE team_id = ? AND key = ?", (team_id, worship.key)
            ).fetchone()
            if not exists:
                max_order = c.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) FROM roles WHERE team_id = ?",
                    (team_id,),
                ).fetchone()[0]
                c.execute(
                    """INSERT INTO roles
                           (team_id, key, emoji, title, slots, plural, sort_order)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (team_id, worship.key, worship.emoji, worship.title, worship.slots,
                     worship.plural, max_order + 1),
                )
        c.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('worship_seeded_v1', '1')"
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


def _rebuild_table(c, name: str, create_ddl: str, columns_sql: str, select_sql: str):
    saved = [
        r["sql"] for r in c.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = ? "
            "AND type IN ('index', 'trigger') AND sql IS NOT NULL",
            (name,),
        )
    ]
    c.execute(f"ALTER TABLE {name} RENAME TO {name}_old")
    c.execute(create_ddl)
    c.execute(f"INSERT INTO {name} ({columns_sql}) SELECT {select_sql} FROM {name}_old")
    c.execute(f"DROP TABLE {name}_old")
    for ddl in saved:
        ddl = re.sub(
            r"^\s*CREATE\s+(UNIQUE\s+INDEX|INDEX|TRIGGER)\b",
            lambda m: "CREATE " + m.group(1).upper() + " IF NOT EXISTS",
            ddl.strip(), count=1, flags=re.IGNORECASE,
        )
        try:
            c.execute(ddl)
        except sqlite3.OperationalError as e:
            if "already exists" not in str(e).lower():
                raise
    if name != "settings" and name != "declines":
        c.execute(
            f"UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM {name}) "
            "WHERE name = ?",
            (name,),
        )


def _check_foreign_keys():
    with conn() as c:
        bad = c.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"Миграция оставила битые внешние ключи: {len(bad)} строк")


def _reassign_assignment_slots(
    c, ids: list[int], target_id: int, role: Optional[str] = None, kind: Optional[str] = None
):
    """Перенести строки назначений в target_id без коллизий UNIQUE, сохраняя id и порядок."""
    if not ids:
        return
    q = ", ".join("?" for _ in ids)
    rows = c.execute(
        f"SELECT id, role, kind, slot FROM assignments WHERE id IN ({q}) "
        "ORDER BY (kind != 'responsible'), slot, id",
        ids,
    ).fetchall()
    c.execute(f"UPDATE assignments SET slot = -1000000 - id WHERE id IN ({q})", ids)
    used_cache: dict[tuple[str, str], set[int]] = {}
    for row in rows:
        r = role if role is not None else row["role"]
        k = kind if kind is not None else row["kind"]
        key = (r, k)
        if key not in used_cache:
            used_cache[key] = {
                u["slot"] for u in c.execute(
                    "SELECT slot FROM assignments WHERE schedule_id = ? AND role = ? AND kind = ? AND slot >= 0",
                    (target_id, r, k),
                ).fetchall()
            }
        used = used_cache[key]
        slot = 0
        while slot in used:
            slot += 1
        used.add(slot)
        c.execute(
            "UPDATE assignments SET schedule_id = ?, role = ?, kind = ?, slot = ? WHERE id = ?",
            (target_id, r, k, slot, row["id"]),
        )


def _dedupe_schedules_by_date(c, team_expr: str):
    """Слить дубли (team_id, date) до создания UNIQUE(team_id, date), перенеся дочерние строки."""
    duplicates = c.execute(
        f"SELECT {team_expr} AS tid, date FROM schedules GROUP BY {team_expr}, date HAVING COUNT(*) > 1"
    ).fetchall()
    for dup in duplicates:
        rows = c.execute(
            f"SELECT * FROM schedules WHERE {team_expr} = ? AND date = ? ORDER BY (status != 'published'), id",
            (dup["tid"], dup["date"]),
        ).fetchall()
        keep = rows[0]
        for old in rows[1:]:
            moved = c.execute("SELECT id FROM assignments WHERE schedule_id = ?", (old["id"],)).fetchall()
            _reassign_assignment_slots(c, [r["id"] for r in moved], keep["id"])
            c.execute("UPDATE OR IGNORE polls SET schedule_id = ? WHERE schedule_id = ?", (keep["id"], old["id"]))
            c.execute("DELETE FROM polls WHERE schedule_id = ?", (old["id"],))
            c.execute(
                "INSERT OR IGNORE INTO declines (schedule_id, person_id, role) "
                "SELECT ?, person_id, role FROM declines WHERE schedule_id = ?",
                (keep["id"], old["id"]),
            )
            c.execute(
                "UPDATE OR IGNORE published_posts SET schedule_id = ? WHERE schedule_id = ?",
                (keep["id"], old["id"]),
            )
            c.execute("DELETE FROM published_posts WHERE schedule_id = ?", (old["id"],))
            c.execute(
                """UPDATE schedules SET
                       description = COALESCE(description, ?),
                       published_chat_id = COALESCE(published_chat_id, ?),
                       published_message_id = COALESCE(published_message_id, ?),
                       published_snapshot = COALESCE(published_snapshot, ?),
                       sheet_chat_id = COALESCE(sheet_chat_id, ?),
                       sheet_message_id = COALESCE(sheet_message_id, ?)
                   WHERE id = ?""",
                (old["description"], old["published_chat_id"], old["published_message_id"],
                 old["published_snapshot"], old["sheet_chat_id"], old["sheet_message_id"], keep["id"]),
            )
            c.execute("DELETE FROM schedules WHERE id = ?", (old["id"],))


def _ensure_people_team_fk() -> None:
    """Восстановить каскад у старых people, где team_id добавлен простым ALTER TABLE."""
    with conn() as c:
        foreign_keys = c.execute("PRAGMA foreign_key_list(people)").fetchall()
        if any(
            fk["table"] == "teams" and fk["from"] == "team_id" and fk["on_delete"] == "CASCADE"
            for fk in foreign_keys
        ):
            return
        orphan_people = "SELECT id FROM people WHERE team_id NOT IN (SELECT id FROM teams)"
        c.execute(
            f"""DELETE FROM deferred_questions WHERE person_id IN ({orphan_people})
                   OR assignment_id IN (
                       SELECT id FROM assignments WHERE person_id IN ({orphan_people})
                   )"""
        )
        c.execute(f"UPDATE assignments SET person_id = NULL WHERE person_id IN ({orphan_people})")
        c.execute(f"DELETE FROM people WHERE id IN ({orphan_people})")

    columns = (
        "id", "team_id", "name", "username", "tg_id", "max_user_id",
        "active", "keyboard_sent", "created_at",
    )
    ddl = """
        CREATE TABLE people (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            username TEXT,
            tg_id INTEGER UNIQUE,
            max_user_id TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            keyboard_sent INTEGER NOT NULL DEFAULT 0,
            created_at TEXT
        )
    """
    with _rebuild_conn() as c:
        _rebuild_table(c, "people", ddl, ", ".join(columns), ", ".join(columns))
    _check_foreign_keys()


def _rebuild_schedules(team_id: Optional[int] = None):
    """Пересоздать schedules с одним расписанием команды на дату, сохраняя id и дочерние FK."""
    with _rebuild_conn() as c:
        old_cols = {r["name"] for r in c.execute("PRAGMA table_info(schedules)")}
        optional_defs = {
            "description": "TEXT",
            "published_chat_id": "TEXT",
            "published_message_id": "INTEGER",
            "published_version": "INTEGER NOT NULL DEFAULT 0",
            "published_snapshot": "TEXT",
            "publish_notice_sent": "INTEGER NOT NULL DEFAULT 0",
            "sheet_chat_id": "TEXT",
            "sheet_message_id": "INTEGER",
        }
        extra_cols = [col for col in optional_defs if col in old_cols]
        extra_ddl = "".join(f",\n                   {col} {optional_defs[col]}" for col in extra_cols)
        ddl = (
            "CREATE TABLE schedules ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE, "
            "date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft'"
            f"{extra_ddl}, UNIQUE (team_id, date))"
        )
        col_names = ["id", "team_id", "date", "status", *extra_cols]
        if "team_id" not in old_cols and team_id is None:
            team_id = _ensure_default_team(c)
        _dedupe_schedules_by_date(c, "team_id" if "team_id" in old_cols else str(team_id))
        sel_parts = []
        for col in col_names:
            if col == "team_id" and "team_id" not in old_cols:
                sel_parts.append(str(team_id))
            else:
                sel_parts.append(col)
        _rebuild_table(c, "schedules", ddl, ", ".join(col_names), ", ".join(sel_parts))
        c.execute("CREATE INDEX IF NOT EXISTS idx_schedules_team_date ON schedules(team_id, date)")
    _check_foreign_keys()


def _migrate_legacy_service_kinds():
    """Вернуть данные промежуточной схемы main/cleaning в обычные роли."""
    with conn() as c:
        kinds = {r["kind"] for r in c.execute("SELECT DISTINCT kind FROM schedules")}
        unknown = kinds - {"main", "cleaning"}
        if unknown:
            raise RuntimeError(f"Неизвестные типы старых расписаний: {sorted(unknown)}")
        teams = [r["team_id"] for r in c.execute(
            "SELECT DISTINCT team_id FROM schedules WHERE kind = 'cleaning' ORDER BY team_id"
        )]

    for team_id in teams:
        with conn() as c:
            c.execute("BEGIN IMMEDIATE")
            role = c.execute(
                "SELECT key, slots FROM roles WHERE team_id = ? AND key = 'cleaning'", (team_id,)
            ).fetchone()
            if role:
                role_key = role["key"]
                c.execute("UPDATE roles SET combine = 1 WHERE team_id = ? AND key = ?", (team_id, role_key))
            else:
                role_key = "cleaning"
                c.execute(
                    """INSERT INTO roles (team_id, key, emoji, title, slots, plural, sort_order, combine)
                       VALUES (?, ?, '🧹', 'Уборка', 2, 'Уборка',
                               (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM roles WHERE team_id = ?), 1)""",
                    (team_id, role_key, team_id),
                )

            legacy = c.execute(
                "SELECT * FROM schedules WHERE team_id = ? AND kind = 'cleaning' ORDER BY date, id",
                (team_id,),
            ).fetchall()
            for old in legacy:
                main = c.execute(
                    "SELECT * FROM schedules WHERE team_id = ? AND date = ? AND kind = 'main'",
                    (team_id, old["date"]),
                ).fetchone()
                if main is None:
                    target_id = old["id"]
                    moved = c.execute("SELECT id FROM assignments WHERE schedule_id = ?", (target_id,)).fetchall()
                    _reassign_assignment_slots(
                        c, [r["id"] for r in moved], target_id, role=role_key, kind="responsible"
                    )
                    c.execute("UPDATE schedules SET kind = 'main' WHERE id = ?", (target_id,))
                    c.execute("UPDATE OR IGNORE polls SET role = ?, kind = 'responsible' WHERE schedule_id = ?", (role_key, target_id))
                    c.execute(
                        "DELETE FROM polls WHERE schedule_id = ? AND (role != ? OR kind != 'responsible')",
                        (target_id, role_key),
                    )
                    c.execute(
                        "INSERT OR IGNORE INTO declines (schedule_id, person_id, role) "
                        "SELECT schedule_id, person_id, ? FROM declines WHERE schedule_id = ?",
                        (role_key, target_id),
                    )
                    c.execute("DELETE FROM declines WHERE schedule_id = ? AND role != ?", (target_id, role_key))
                else:
                    target_id = main["id"]
                    moved = c.execute("SELECT id FROM assignments WHERE schedule_id = ?", (old["id"],)).fetchall()
                    _reassign_assignment_slots(
                        c, [r["id"] for r in moved], target_id, role=role_key, kind="responsible"
                    )
                    c.execute(
                        "UPDATE OR IGNORE polls SET schedule_id = ?, role = ?, kind = 'responsible' WHERE schedule_id = ?",
                        (target_id, role_key, old["id"]),
                    )
                    c.execute("DELETE FROM polls WHERE schedule_id = ?", (old["id"],))
                    c.execute(
                        "INSERT OR IGNORE INTO declines (schedule_id, person_id, role) "
                        "SELECT ?, person_id, ? FROM declines WHERE schedule_id = ?",
                        (target_id, role_key, old["id"]),
                    )
                    c.execute("UPDATE OR IGNORE published_posts SET schedule_id = ? WHERE schedule_id = ?", (target_id, old["id"]))
                    c.execute("DELETE FROM published_posts WHERE schedule_id = ?", (old["id"],))
                    c.execute(
                        """UPDATE schedules SET
                               description = COALESCE(description, ?),
                               status = CASE WHEN ? = 'published' THEN 'published' ELSE status END,
                               published_chat_id = COALESCE(published_chat_id, ?),
                               published_message_id = COALESCE(published_message_id, ?),
                               published_snapshot = COALESCE(published_snapshot, ?),
                               sheet_chat_id = COALESCE(sheet_chat_id, ?),
                               sheet_message_id = COALESCE(sheet_message_id, ?)
                           WHERE id = ?""",
                        (old["description"], old["status"], old["published_chat_id"],
                         old["published_message_id"], old["published_snapshot"],
                         old["sheet_chat_id"], old["sheet_message_id"], target_id),
                    )
                    c.execute("DELETE FROM schedules WHERE id = ?", (old["id"],))

                max_slot = c.execute(
                    "SELECT COALESCE(MAX(slot), -1) + 1 FROM assignments "
                    "WHERE schedule_id = ? AND role = ? AND kind = 'responsible'",
                    (target_id, role_key),
                ).fetchone()[0]
                c.execute(
                    "UPDATE roles SET slots = MAX(slots, ?) WHERE team_id = ? AND key = ?",
                    (max_slot, team_id, role_key),
                )
    if teams:
        _check_foreign_keys()

_GROUP_ARCHIVE_KEYS = (
    "'publish_chat', 'publish_chat_title', 'publish_chat_archived', "
    "'migration_group_chat_id', 'migration_group_chat_title'"
)


def _migrate_group_publish_settings():
    """Перенести legacy-чат в teams; конфликтный архив не привязывать повторно без ручного выбора."""
    with conn() as c:
        rows = c.execute(
            "SELECT team_id, key, value FROM settings WHERE key IN ('publish_chat', 'publish_chat_title')"
        ).fetchall()
        archived = {
            r["team_id"] for r in c.execute(
                "SELECT team_id FROM settings WHERE key = 'publish_chat_archived'"
            ).fetchall()
        }
        by_team: dict[int, dict[str, str]] = {}
        for r in rows:
            by_team.setdefault(r["team_id"], {})[r["key"]] = r["value"]
        for team_id, vals in by_team.items():
            legacy_chat = (vals.get("publish_chat") or "").strip()
            if team_id in archived:
                team = c.execute("SELECT group_chat_id FROM teams WHERE id = ?", (team_id,)).fetchone()
                current = team["group_chat_id"] if team else None
                if current is None or str(current) != legacy_chat:
                    continue
            if not legacy_chat:
                c.execute(
                    f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
                    (team_id,),
                )
                continue
            try:
                chat_id = int(legacy_chat)
            except ValueError:
                log.warning("нечисловой чат команды %s не перенесён; legacy-настройка сохранена", team_id)
                continue
            team = c.execute("SELECT group_chat_id FROM teams WHERE id = ?", (team_id,)).fetchone()
            current = team["group_chat_id"] if team else None
            if current is not None and str(current) == legacy_chat:
                can_delete = True
            elif current is not None:
                can_delete = False
            else:
                owner = c.execute(
                    "SELECT id FROM teams WHERE group_chat_id = ? AND id != ?", (legacy_chat, team_id)
                ).fetchone()
                if owner:
                    can_delete = False
                else:
                    c.execute(
                        "UPDATE teams SET group_chat_id = ?, group_chat_title = COALESCE(group_chat_title, ?) "
                        "WHERE id = ?",
                        (chat_id, vals.get("publish_chat_title") or None, team_id),
                    )
                    can_delete = True
            if can_delete:
                c.execute(
                    f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
                    (team_id,),
                )
            else:
                c.execute(
                    "INSERT INTO settings (team_id, key, value) VALUES (?, 'publish_chat_archived', '1') "
                    "ON CONFLICT(team_id, key) DO UPDATE SET value = '1'",
                    (team_id,),
                )
                log.warning("чат публикации команды %s не перенесён; legacy-настройка сохранена в архиве", team_id)

def _rebuild_settings(team_id: int):
    """Пересоздать settings с PRIMARY KEY(team_id, key) вместо PRIMARY KEY(key)."""
    with _rebuild_conn() as c:
        ddl = (
            "CREATE TABLE settings (team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE, "
            "key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (team_id, key))"
        )
        _rebuild_table(c, "settings", ddl, "team_id, key, value", f"{team_id}, key, value")
    _check_foreign_keys()


def _fix_dangling_schedule_fk():
    """Починить REFERENCES schedules_old в дочерних таблицах после старых багов SQLite."""
    with conn() as c:
        broken = set()
        for name in ("assignments", "declines", "polls"):
            row = c.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (name,)
            ).fetchone()
            if row and "schedules_old" in row["sql"]:
                broken.add(name)
    if "assignments" in broken:
        _rebuild_assignments()
    if "declines" in broken:
        _rebuild_declines_fk()
    if "polls" in broken:
        _rebuild_polls()


ASSIGNMENTS_DDL = """CREATE TABLE assignments (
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


def _rebuild_assignments():
    """Пересоздать assignments с уникальностью (schedule_id, role, kind, slot)."""
    with _rebuild_conn() as c:
        old_cols = {r["name"] for r in c.execute("PRAGMA table_info(assignments)")}
        raw = [dict(r) for r in c.execute("SELECT * FROM assignments ORDER BY id")]
        trainee_slots: dict[tuple[int, str], int] = {}
        cols = (
            "id", "schedule_id", "role", "slot", "person_id", "status", "asked_at",
            "reminded_at", "remind_count", "reserved", "kind", "source", "message_id",
            "escalated_at",
        )
        defaults = {
            "person_id": None, "status": "pending", "asked_at": None, "reminded_at": None,
            "remind_count": 0, "reserved": 0, "kind": "responsible", "source": "auto",
            "message_id": None, "escalated_at": None,
        }
        values = []
        for row in raw:
            kind = row.get("kind") or defaults["kind"]
            slot = row["slot"]
            if kind == "trainee":
                key = (row["schedule_id"], row["role"])
                slot = trainee_slots.get(key, 0)
                trainee_slots[key] = slot + 1
            record = {}
            for col in cols:
                record[col] = slot if col == "slot" else (
                    row[col] if col in old_cols else defaults.get(col)
                )
            record["kind"] = kind
            values.append(tuple(record[col] for col in cols))
        c.execute("ALTER TABLE assignments RENAME TO assignments_old")
        c.execute(ASSIGNMENTS_DDL)
        c.executemany(
            f"INSERT INTO assignments ({', '.join(cols)}) VALUES ({', '.join(['?'] * len(cols))})",
            values,
        )
        c.execute("DROP TABLE assignments_old")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_assignments_person ON assignments(person_id, status)"
        )
        c.execute(
            "UPDATE sqlite_sequence SET seq = (SELECT COALESCE(MAX(id), 0) FROM assignments) "
            "WHERE name = 'assignments'"
        )
    _check_foreign_keys()


def _rebuild_polls():
    """Пересоздать polls с уникальностью (schedule_id, role, person_id, kind)."""
    cols = (
        "id, schedule_id, role, person_id, status, message_id, reminder_message_id, "
        "kind, assignment_id, created_at, reminded_at, remind_count"
    )
    sel = (
        "id, schedule_id, role, person_id, status, message_id, reminder_message_id, "
        "COALESCE(kind, 'responsible'), assignment_id, created_at, reminded_at, "
        "COALESCE(remind_count, 0)"
    )
    ddl = (
        "CREATE TABLE polls (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE, "
        "role TEXT NOT NULL, person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE, "
        "status TEXT NOT NULL DEFAULT 'pending', message_id INTEGER, reminder_message_id INTEGER, "
        "kind TEXT NOT NULL DEFAULT 'responsible', assignment_id INTEGER, created_at TEXT NOT NULL, "
        "reminded_at TEXT, remind_count INTEGER NOT NULL DEFAULT 0, "
        "UNIQUE (schedule_id, role, person_id, kind))"
    )
    with _rebuild_conn() as c:
        _rebuild_table(c, "polls", ddl, cols, sel)
        c.execute("CREATE INDEX IF NOT EXISTS idx_polls_schedule ON polls(schedule_id, role)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_polls_person ON polls(person_id)")
    _check_foreign_keys()


def _rebuild_declines_fk():
    with _rebuild_conn() as c:
        ddl = (
            "CREATE TABLE declines ("
            "schedule_id INTEGER NOT NULL REFERENCES schedules(id) ON DELETE CASCADE, "
            "person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE, "
            "role TEXT NOT NULL, PRIMARY KEY (schedule_id, person_id, role))"
        )
        _rebuild_table(
            c, "declines", ddl, "schedule_id, person_id, role", "schedule_id, person_id, role"
        )
    _check_foreign_keys()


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
        c.execute("BEGIN IMMEDIATE")
        if chat_id is not None:
            owner = c.execute(
                "SELECT id FROM teams WHERE group_chat_id = ? AND id != ?", (chat_id, team_id)
            ).fetchone()
            if owner:
                raise ValueError("Эта группа уже привязана к другой команде")
        c.execute(
            "UPDATE teams SET group_chat_id = ?, group_chat_title = ? WHERE id = ?",
            (chat_id, chat_title, team_id),
        )
        c.execute(
            f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
            (team_id,),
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
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"], bool(r["combine"]))
        for r in rows
    ]




def role_by_key(team_id: int, key: str) -> Optional[Role]:
    with conn() as c:
        r = c.execute(
            "SELECT * FROM roles WHERE team_id = ? AND key = ?", (team_id, key)
        ).fetchone()
    return (
        Role(r["key"], r["emoji"], r["title"], r["slots"], r["plural"], bool(r["combine"]))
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
        c.execute("BEGIN IMMEDIATE")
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


def toggle_role_combine(team_id: int, key: str) -> Optional[bool]:
    role = role_by_key(team_id, key)
    if not role:
        return None
    new_value = not role.combine
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "UPDATE roles SET combine = ? WHERE team_id = ? AND key = ?",
            (1 if new_value else 0, team_id, key),
        )
        if new_value:
            _convert_kind_rows(c, team_id, key, "trainee", "responsible")
    return new_value


def delete_role(team_id: int, key: str) -> list[int]:
    """Удалить роль вместе с навыками и будущими назначениями/опросами.

    Возвращает id расписаний, затронутых удалением, чтобы вызывающий синхронизировал посты.
    """
    today = local_now().date().isoformat()
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        schedule_ids = [
            r["id"] for r in c.execute(
                "SELECT id, date FROM schedules WHERE team_id = ? AND date >= ?",
                (team_id, today),
            ) if not service_started(team_id, r["date"])
        ]
        if schedule_ids:
            marks = ", ".join("?" for _ in schedule_ids)
            params = [key, *schedule_ids]
            c.execute(
                f"""DELETE FROM deferred_questions WHERE assignment_id IN (
                       SELECT id FROM assignments WHERE role = ? AND schedule_id IN ({marks})
                   )""",
                params,
            )
            c.execute(
                f"DELETE FROM assignments WHERE role = ? AND schedule_id IN ({marks})", params,
            )
            c.execute(f"DELETE FROM polls WHERE role = ? AND schedule_id IN ({marks})", params)
            c.execute(f"DELETE FROM declines WHERE role = ? AND schedule_id IN ({marks})", params)
        affected = schedule_ids
        c.execute(
            """DELETE FROM skills WHERE role = ?
               AND person_id IN (SELECT id FROM people WHERE team_id = ?)""",
            (key, team_id),
        )
        c.execute("DELETE FROM roles WHERE team_id = ? AND key = ?", (team_id, key))
        c.execute("DELETE FROM role_curators WHERE team_id = ? AND role = ?", (team_id, key))
        return affected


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
    """Запомнить решение без дублей: один итоговый сигнал на человека, роль и дату."""
    weekday = _date.fromisoformat(iso_date[:10]).weekday()
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if kind in {"confirm", "decline"}:
            c.execute(
                "DELETE FROM signals WHERE person_id = ? AND role = ? AND date = ? "
                "AND kind IN ('confirm', 'decline')",
                (person_id, role, iso_date),
            )
        else:
            c.execute(
                "DELETE FROM signals WHERE kind = ? AND person_id = ? AND role = ? AND date = ?",
                (kind, person_id, role, iso_date),
            )
        c.execute(
            """INSERT INTO signals (kind, person_id, role, weekday, date, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (kind, person_id, role, weekday, iso_date[:10],
             local_now().isoformat(timespec="seconds")),
        )


def delete_signal(kind: str, person_id: int, role: str, iso_date: str):
    with conn() as c:
        c.execute(
            "DELETE FROM signals WHERE kind = ? AND person_id = ? AND role = ? AND date = ?",
            (kind, person_id, role, iso_date),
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
    "auto_enabled": "1",        # автопилот всегда включён
    "service_days": "6",        # дни служений: 0=пн … 6=вс, через запятую
    "lead_days": "4",           # за сколько дней собирать расписание и рассылать вопросы
    "auto_publish": "1",        # 1 — публиковать самому, 0 — спрашивать куратора
    "publish_hours": "24",      # за сколько часов до служения публиковать
    "publish_chat": "",         # куда публиковать
    "publish_chat_title": "",
    "publish_thread_id": "",    # тема (топик) форума внутри publish_chat, если задана
    "publish_thread_title": "",
    "service_start_time": "",   # ЧЧ:ММ, во сколько начинается служение
}


def get_setting(team_id: int, key: str) -> str:
    with conn() as c:
        if key == "publish_chat":
            row = c.execute("SELECT group_chat_id FROM teams WHERE id = ?", (team_id,)).fetchone()
            if row and row["group_chat_id"] is not None:
                return str(row["group_chat_id"])
            return DEFAULTS.get(key, "")
        if key == "publish_chat_title":
            row = c.execute("SELECT group_chat_title FROM teams WHERE id = ?", (team_id,)).fetchone()
            return (row["group_chat_title"] or "") if row else ""
        row = c.execute(
            "SELECT value FROM settings WHERE team_id = ? AND key = ?", (team_id, key)
        ).fetchone()
        return row["value"] if row else DEFAULTS.get(key, "")


def set_setting(team_id: int, key: str, value):
    if key == "publish_chat":
        if value is None or str(value).strip() == "":
            set_team_group(team_id, None, None)
            with conn() as c:
                c.execute(
                    f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
                    (team_id,),
                )
            return
        raw = str(value).strip()
        try:
            chat_id = int(raw)
        except ValueError:
            chat_id = raw
        with conn() as c:
            row = c.execute("SELECT group_chat_title FROM teams WHERE id = ?", (team_id,)).fetchone()
        title = (row["group_chat_title"] if row else None) or raw
        set_team_group(team_id, chat_id, title)
        with conn() as c:
            c.execute(
                f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
                (team_id,),
            )
        return
    if key == "publish_chat_title":
        with conn() as c:
            c.execute(
                "UPDATE teams SET group_chat_title = ? WHERE id = ?",
                ("" if value is None else str(value), team_id),
            )
            c.execute(
                f"DELETE FROM settings WHERE team_id = ? AND key IN ({_GROUP_ARCHIVE_KEYS})",
                (team_id,),
            )
        return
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
            "INSERT OR IGNORE INTO mirror_map (target, target_id, source, source_id, created_at) "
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


def mirror_cleanup(days: int = 90):
    cutoff = (local_now() - __import__("datetime").timedelta(days=days)).isoformat(timespec="seconds")
    with conn() as c:
        c.execute("DELETE FROM mirror_map WHERE created_at < ?", (cutoff,))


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


def service_started(team_id: int, iso_date: str, now: Optional[_datetime] = None) -> bool:
    """Единая проверка начала даты; настройки уже начавшегося события не переоткрывают его."""
    day = _date.fromisoformat(iso_date)
    now = now or local_now()
    if day != now.date():
        return day < now.date()
    start = service_start_for(team_id, iso_date)
    if not start:
        return True
    hour, minute = (int(part) for part in start.split(":"))
    return now >= _datetime.combine(day, _time(hour=hour, minute=minute))


def set_service_start(team_id: int, weekday: int, hhmm: Optional[str]):
    today = local_now().date().isoformat()
    if local_now().weekday() == weekday and service_started(team_id, today):
        raise ValueError("Служение уже началось — время этой даты менять нельзя")
    if local_now().weekday() == weekday and hhmm is None and service_start_for(team_id, today):
        raise ValueError("Нельзя удалить время сегодняшнего события: оно сразу станет начавшимся в 00:00")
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
            new_name = (
                first_name[:80] if (first_name and (placeholder or not row["name"])) else row["name"]
            )
            new_username = username or row["username"]
            c.execute(
                "UPDATE people SET name = ?, username = ? WHERE id = ?",
                (new_name, new_username, row["id"]),
            )
            return c.execute("SELECT * FROM people WHERE id = ?", (row["id"],)).fetchone()
        by_nick = None
        if username:
            by_nick = c.execute(
                "SELECT * FROM people WHERE team_id = ? AND tg_id IS NULL "
                "AND lower(username) = lower(?) ORDER BY id LIMIT 1",
                (team_id, username),
            ).fetchone()
        if by_nick:
            c.execute(
                "UPDATE people SET tg_id = ? WHERE id = ?",
                (tg_id, by_nick["id"]),
            )
            _update_identity_in(c, by_nick["id"], first_name, username)
            return c.execute("SELECT * FROM people WHERE id = ?", (by_nick["id"],)).fetchone()
        cur = c.execute(
            "INSERT INTO people (team_id, name, username, tg_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (team_id, first_name[:80] if first_name else f"id {tg_id}", username or None, tg_id,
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


def get_person_by_max_user_id(max_user_id: str) -> Optional[sqlite3.Row]:
    max_user_id = (max_user_id or "").strip()
    if not max_user_id:
        return None
    with conn() as c:
        return c.execute(
            "SELECT * FROM people WHERE max_user_id = ? LIMIT 1", (max_user_id,)
        ).fetchone()


def set_person_max_user_id(person_id: int, max_user_id: Optional[str]) -> bool:
    value = (max_user_id or "").strip() or None
    with conn() as c:
        try:
            cur = c.execute("UPDATE people SET max_user_id = ? WHERE id = ?", (value, person_id))
        except sqlite3.IntegrityError:
            return False
        return cur.rowcount > 0


def upsert_passive_max_person(
    max_user_id: str, first_name: Optional[str] = None, team_id: Optional[int] = None
) -> Optional[sqlite3.Row]:
    """Пассивно завести/обновить человека MAX строго по max_user_id (можно позиционно с team_id=).

    Никогда не ищет по имени или нику и не трогает tg_id. Новая запись требует team_id;
    при смене команды у уже известного max_user_id возвращает None.
    """
    max_user_id = (max_user_id or "").strip()
    if not max_user_id:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT * FROM people WHERE max_user_id = ? LIMIT 1", (max_user_id,)
        ).fetchone()
        if row:
            if team_id is not None and row["team_id"] != team_id:
                return None
            placeholder = not row["name"] or row["name"].startswith(("id ", "max "))
            new_name = (first_name or row["name"] or "")[:80] if placeholder else row["name"]
            c.execute("UPDATE people SET name = ? WHERE id = ?", (new_name, row["id"]))
            return c.execute("SELECT * FROM people WHERE id = ?", (row["id"],)).fetchone()
        if team_id is None:
            return None
        clean_name = first_name.strip() if first_name and first_name.strip() else ""
        name = (clean_name or f"max {max_user_id}")[:80]
        cur = c.execute(
            "INSERT INTO people (team_id, name, username, tg_id, max_user_id, active, created_at) "
            "VALUES (?, ?, NULL, NULL, ?, 1, ?)",
            (team_id, name, max_user_id, local_now().isoformat(timespec="seconds")),
        )
        return c.execute("SELECT * FROM people WHERE id = ?", (cur.lastrowid,)).fetchone()


def update_identity(person_id: int, name: Optional[str], username: Optional[str]):
    """Обновить имя/ник, не затирая уже заданное вручную пустыми значениями."""
    with conn() as c:
        _update_identity_in(c, person_id, name, username)


def _update_identity_in(c, person_id: int, name: Optional[str], username: Optional[str]):
    row = c.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
    if not row:
        return
    # имя-заглушку («id 12345») всегда заменяем на настоящее
    placeholder = row["name"].startswith("id ")
    new_name = name[:80] if (name and (placeholder or not row["name"])) else row["name"]
    new_username = (username or "").lstrip("@") or row["username"]
    if username and new_username != row["username"]:
        clash = c.execute(
            "SELECT 1 FROM people WHERE team_id = ? AND id != ? "
            "AND lower(username) = lower(?) LIMIT 1",
            (row["team_id"], person_id, new_username),
        ).fetchone()
        if clash:
            new_username = row["username"]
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
    today = local_now().date().isoformat()
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        schedule_ids = [
            r["id"] for r in c.execute("SELECT id, team_id, date FROM schedules WHERE date >= ?", (today,))
            if not service_started(r["team_id"], r["date"])
        ]
        c.execute(
            """DELETE FROM deferred_questions WHERE person_id = ? OR assignment_id IN (
                   SELECT id FROM assignments WHERE person_id = ?
               )""",
            (person_id, person_id),
        )
        if schedule_ids:
            marks = ", ".join("?" for _ in schedule_ids)
            c.execute(
                f"""UPDATE assignments SET person_id = NULL, status = 'vacant', reserved = 0
                       WHERE person_id = ? AND schedule_id IN ({marks})""",
                (person_id, *schedule_ids),
            )
        c.execute(
            "UPDATE assignments SET person_id = NULL WHERE person_id = ?", (person_id,)
        )
        c.execute("DELETE FROM people WHERE id = ?", (person_id,))


def add_person(team_id: int, name: str, username: Optional[str], skills: Iterable[tuple[str, str]]) -> int:
    username = (username or "").lstrip("@") or None
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if username:
            dup = c.execute(
                "SELECT 1 FROM people WHERE team_id = ? AND lower(username) = lower(?) LIMIT 1",
                (team_id, username),
            ).fetchone()
            if dup:
                raise ValueError("Человек с таким @ником уже есть в команде")
        cur = c.execute(
            "INSERT INTO people (team_id, name, username, created_at) VALUES (?, ?, ?, ?)",
            (team_id, name, username, local_now().isoformat(timespec="seconds")),
        )
        pid = cur.lastrowid
        normalized = {}
        for role, mastery in skills:
            if mastery not in {"responsible", "trainee"}:
                raise ValueError("Неизвестный уровень навыка")
            if mastery == "trainee":
                for k in [k for k, v in normalized.items() if v == "trainee"]:
                    del normalized[k]
            normalized[role] = mastery
        for role, mastery in normalized.items():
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
            # Обучение возможно только в одной роли: перевод в стажёры другой
            # роли снимает прежнюю, а не блокирует переключение.
            c.execute(
                "DELETE FROM skills WHERE person_id = ? AND mastery = 'trainee' AND role != ?",
                (person_id, role),
            )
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
    """Сколько опубликованных дат прошло после участия в обычной, не совмещаемой роли."""
    before = before_date[:10]
    with conn() as c:
        rows = c.execute(
            """WITH last_served AS (
                   SELECT a.person_id, MAX(s.date) AS last_date
                   FROM assignments a JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date < ?
                     AND a.status = 'confirmed' AND a.person_id IS NOT NULL
                     AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                   GROUP BY a.person_id
               )
               SELECT p.id, COUNT(s.id) AS missed
               FROM people p
               LEFT JOIN last_served ls ON ls.person_id = p.id
               LEFT JOIN schedules s ON s.team_id = p.team_id AND s.status = 'published'
                AND s.date < ? AND s.date > COALESCE(ls.last_date, '')
               WHERE p.team_id = ? AND p.active = 1
               GROUP BY p.id""",
            (team_id, before, before, team_id),
        ).fetchall()
        return {r["id"]: r["missed"] for r in rows}

def service_totals(team_id: int, before_date: str) -> dict[int, int]:
    """Число опубликованных дат с подтверждением в обычных ролях до указанной даты."""
    before = before_date[:10]
    with conn() as c:
        rows = c.execute(
            """SELECT p.id, COUNT(DISTINCT a.schedule_id) AS n
               FROM people p
               LEFT JOIN schedules s ON s.team_id = p.team_id
                    AND s.status = 'published' AND s.date < ?
               LEFT JOIN assignments a ON a.schedule_id = s.id AND a.person_id = p.id
                    AND a.status = 'confirmed'
                    AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
               WHERE p.team_id = ? GROUP BY p.id""",
            (before, team_id),
        ).fetchall()
        return {r["id"]: r["n"] for r in rows}

def role_gaps(team_id: int, role_key: str, before_date: str) -> dict[int, int]:
    """Сколько опубликованных дат прошло с последнего участия именно в этой роли."""
    before = before_date[:10]
    with conn() as c:
        rows = c.execute(
            """WITH last_in_role AS (
                   SELECT a.person_id, MAX(s.date) AS last_date
                   FROM assignments a JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date < ?
                     AND a.status = 'confirmed' AND a.person_id IS NOT NULL AND a.role = ?
                   GROUP BY a.person_id
               )
               SELECT p.id, COUNT(s.id) AS missed
               FROM people p
               LEFT JOIN last_in_role lr ON lr.person_id = p.id
               LEFT JOIN schedules s ON s.team_id = p.team_id AND s.status = 'published'
                AND s.date < ? AND s.date > COALESCE(lr.last_date, '')
               WHERE p.team_id = ? AND p.active = 1
               GROUP BY p.id""",
            (team_id, before, role_key, before, team_id),
        ).fetchall()
        return {r["id"]: r["missed"] for r in rows}

def service_streaks(team_id: int, before_date: str) -> dict[int, int]:
    """Сколько последних опубликованных дат подряд человек участвовал в обычных ролях."""
    before = before_date[:10]
    with conn() as c:
        dates = [r["date"] for r in c.execute(
            "SELECT date FROM schedules WHERE team_id = ? AND status = 'published' "
            "AND date < ? ORDER BY date DESC", (team_id, before),
        )]
        rows = c.execute(
            """SELECT DISTINCT s.date, a.person_id
               FROM assignments a JOIN schedules s ON s.id = a.schedule_id
               WHERE s.team_id = ? AND s.status = 'published' AND s.date < ?
                 AND a.status = 'confirmed' AND a.person_id IS NOT NULL
                 AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)""",
            (team_id, before),
        ).fetchall()
    served_dates: dict[int, set[str]] = {}
    for r in rows:
        served_dates.setdefault(r["person_id"], set()).add(r["date"])
    streaks: dict[int, int] = {}
    for pid in served_dates:
        count = 0
        for d in dates:
            if d in served_dates[pid]:
                count += 1
            else:
                break
        streaks[pid] = count
    return streaks

def people_service_stats(team_id: int, iso_date: str, month_first: str) -> list[sqlite3.Row]:
    """Сводка по каждому активному человеку для листа расписания."""
    before = iso_date[:10]
    with conn() as c:
        return c.execute(
            """SELECT p.id, p.name, p.username, p.tg_id,
                   COALESCE(m.served_month, 0) AS served_month,
                   COALESCE(extra.other_month, 0) AS extra_month,
                   ls.last_date AS last_date
               FROM people p
               LEFT JOIN (
                   SELECT a.person_id, COUNT(DISTINCT s.id) AS served_month
                   FROM assignments a JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date BETWEEN ? AND ?
                     AND a.status = 'confirmed'
                     AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                   GROUP BY a.person_id
               ) m ON m.person_id = p.id
               LEFT JOIN (
                   SELECT a.person_id, COUNT(DISTINCT s.id) AS other_month
                   FROM assignments a JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date BETWEEN ? AND ?
                     AND a.status = 'confirmed'
                     AND a.role IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                   GROUP BY a.person_id
               ) extra ON extra.person_id = p.id
               LEFT JOIN (
                   SELECT a.person_id, MAX(s.date) AS last_date
                   FROM assignments a JOIN schedules s ON s.id = a.schedule_id
                   WHERE s.team_id = ? AND s.status = 'published' AND s.date < ?
                     AND a.status = 'confirmed'
                     AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                   GROUP BY a.person_id
               ) ls ON ls.person_id = p.id
               WHERE p.team_id = ? AND p.active = 1 ORDER BY p.name""",
            (team_id, month_first, before, team_id, month_first, before, team_id, before, team_id),
        ).fetchall()

def drop_skill(person_id: int, role: str):
    with conn() as c:
        c.execute("DELETE FROM skills WHERE person_id = ? AND role = ?", (person_id, role))


def set_active(person_id: int, active: bool):
    with conn() as c:
        c.execute("UPDATE people SET active = ? WHERE id = ?", (1 if active else 0, person_id))


def bind_tg_id(username: str, tg_id: int) -> Optional[sqlite3.Row]:
    """Привязать telegram id к свободной записи по username, не перехватывая чужой tg_id."""
    username = (username or "").lstrip("@")
    if not username:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT * FROM people WHERE lower(username) = lower(?) "
            "AND (tg_id IS NULL OR tg_id = ?) ORDER BY (tg_id IS NOT NULL) DESC, id LIMIT 1",
            (username, tg_id),
        ).fetchone()
        if row and row["tg_id"] is None:
            c.execute("UPDATE people SET tg_id = ? WHERE id = ? AND tg_id IS NULL", (tg_id, row["id"]))
        return row


def _merge_people_in(c, src_id: int, dst_id: int):
    """Перенести связи строки src в dst внутри текущей транзакции и удалить пустой src."""
    src = c.execute("SELECT team_id FROM people WHERE id = ?", (src_id,)).fetchone()
    dst = c.execute("SELECT team_id FROM people WHERE id = ?", (dst_id,)).fetchone()
    if src is None or dst is None or dst["team_id"] != src["team_id"]:
        raise ValueError("нельзя объединять людей из разных команд")
    src_team = src["team_id"]
    dst_skills = {r["role"]: r["mastery"] for r in c.execute(
        "SELECT role, mastery FROM skills WHERE person_id = ?", (dst_id,)
    )}
    has_trainee = any(v == "trainee" for v in dst_skills.values())
    for s in c.execute("SELECT role, mastery FROM skills WHERE person_id = ?", (src_id,)).fetchall():
        role, mastery = s["role"], s["mastery"]
        if role in dst_skills:
            continue
        if mastery == "trainee":
            if has_trainee:
                continue
            has_trainee = True
        c.execute(
            "INSERT INTO skills (person_id, role, mastery) VALUES (?, ?, ?)",
            (dst_id, role, mastery),
        )
    for a in c.execute("SELECT * FROM assignments WHERE person_id = ?", (src_id,)).fetchall():
        used = c.execute(
            "SELECT 1 FROM assignments WHERE schedule_id = ? AND role = ? AND kind = ? "
            "AND slot = ? AND id != ?",
            (a["schedule_id"], a["role"], a["kind"], a["slot"], a["id"]),
        ).fetchone()
        if used:
            continue
        c.execute("UPDATE assignments SET person_id = ? WHERE id = ?", (dst_id, a["id"]))
    c.execute("UPDATE OR IGNORE declines SET person_id = ? WHERE person_id = ?", (dst_id, src_id))
    for p in c.execute("SELECT * FROM polls WHERE person_id = ?", (src_id,)).fetchall():
        exists = c.execute(
            "SELECT 1 FROM polls WHERE schedule_id = ? AND role = ? AND person_id = ? AND kind = ?",
            (p["schedule_id"], p["role"], dst_id, p["kind"]),
        ).fetchone()
        if not exists:
            c.execute("UPDATE polls SET person_id = ? WHERE id = ?", (dst_id, p["id"]))
    c.execute("UPDATE signals SET person_id = ? WHERE person_id = ?", (dst_id, src_id))
    c.execute(
        "UPDATE OR IGNORE deferred_questions SET person_id = ? WHERE person_id = ?",
        (dst_id, src_id),
    )
    c.execute("DELETE FROM people WHERE id = ? AND team_id = ?", (src_id, src_team))


def link_person(
    tg_id: int,
    username: Optional[str],
    first_name: Optional[str],
    team_id: Optional[int] = None,
) -> Optional[sqlite3.Row]:
    """Привязать telegram id к записи человека без потери назначений и чужих tg_id.

    Приоритет всегда у записи, где уже стоит этот tg_id; двойник с тем же ником
    внутри той же команды аккуратно сливается в неё в одной транзакции. Без team_id
    ник не привязывается автоматически, если свободные карточки найдены в разных командах.
    """
    username = (username or "").lstrip("@")
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        by_id = c.execute("SELECT * FROM people WHERE tg_id = ?", (tg_id,)).fetchone()
        if by_id:
            _update_identity_in(c, by_id["id"], first_name, username)
            if username:
                dup = c.execute(
                    "SELECT id FROM people WHERE team_id = ? AND id != ? "
                    "AND tg_id IS NULL AND lower(username) = lower(?) ORDER BY id LIMIT 1",
                    (by_id["team_id"], by_id["id"], username),
                ).fetchone()
                if dup:
                    _merge_people_in(c, dup["id"], by_id["id"])
                    _update_identity_in(c, by_id["id"], None, username)
            return c.execute("SELECT * FROM people WHERE id = ?", (by_id["id"],)).fetchone()

        by_nick = None
        if username:
            sql = "SELECT * FROM people WHERE lower(username) = lower(?) AND tg_id IS NULL"
            params: list = [username]
            if team_id is not None:
                sql += " AND team_id = ?"
                params.append(team_id)
            sql += (
                " ORDER BY (SELECT COUNT(*) FROM skills s WHERE s.person_id = people.id) DESC, id"
            )
            candidates = c.execute(sql, tuple(params)).fetchall()
            if team_id is None and len({r["team_id"] for r in candidates}) > 1:
                return None
            by_nick = candidates[0] if candidates else None
        if not by_nick:
            return None
        _update_identity_in(c, by_nick["id"], first_name, username)
        c.execute("UPDATE people SET tg_id = ? WHERE id = ? AND tg_id IS NULL", (tg_id, by_nick["id"]))
        return c.execute("SELECT * FROM people WHERE id = ?", (by_nick["id"],)).fetchone()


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
        if chat_id is not None and message_id is not None:
            c.execute(
                """INSERT INTO published_posts (schedule_id, platform, chat_id, message_id, thread_id)
                   VALUES (?, 'tg', ?, ?, NULLIF((SELECT value FROM settings
                        WHERE team_id = (SELECT team_id FROM schedules WHERE id = ?)
                        AND key = 'publish_thread_id'), ''))
                   ON CONFLICT(platform, chat_id, message_id) DO NOTHING""",
                (schedule_id, str(chat_id), str(message_id), schedule_id),
            )


def add_published_post(schedule_id: int, platform: str, chat_id, message_id, thread_id=None):
    """Зарегистрировать копию поста расписания (площадка tg или max)."""
    with conn() as c:
        c.execute(
            """INSERT INTO published_posts (schedule_id, platform, chat_id, message_id, thread_id)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(platform, chat_id, message_id)
               DO UPDATE SET schedule_id = excluded.schedule_id, thread_id = excluded.thread_id""",
            (schedule_id, platform, str(chat_id), str(message_id), thread_id),
        )


def published_posts(schedule_id: int) -> list[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM published_posts WHERE schedule_id = ? ORDER BY id",
            (schedule_id,),
        ).fetchall()


def published_post_by_message(platform: str, chat_id, message_id) -> Optional[sqlite3.Row]:
    with conn() as c:
        return c.execute(
            "SELECT * FROM published_posts WHERE platform = ? AND chat_id = ? AND message_id = ?",
            (platform, str(chat_id), str(message_id)),
        ).fetchone()


def save_sheet_message(schedule_id: int, chat_id: Optional[str], message_id: Optional[int]):
    with conn() as c:
        c.execute(
            "UPDATE schedules SET sheet_chat_id = ?, sheet_message_id = ? WHERE id = ?",
            (chat_id, message_id, schedule_id),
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
        c.execute(
            "DELETE FROM deferred_questions WHERE assignment_id IN "
            "(SELECT id FROM assignments WHERE schedule_id = ?)",
            (schedule_id,),
        )
        c.execute("DELETE FROM published_posts WHERE schedule_id = ?", (schedule_id,))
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


def _delete_assignments_by_ids(c, ids: list[int]):
    if not ids:
        return
    q = ", ".join(["?"] * len(ids))
    c.execute(f"DELETE FROM deferred_questions WHERE assignment_id IN ({q})", ids)
    c.execute(f"DELETE FROM assignments WHERE id IN ({q})", ids)


def prune_responsible_slots(schedule_id: int, roles: list[Role]):
    """Убрать незащищённые назначения сверх числа мест роли (бронь и confirmed сохраняем)."""
    sched = get_schedule_by_id(schedule_id)
    if not sched or service_started(sched["team_id"], sched["date"]):
        return
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        for role in roles:
            unprotected = {
                r["id"] for r in c.execute(
                    "SELECT id FROM assignments WHERE schedule_id = ? AND role = ? "
                    "AND kind = 'responsible' AND reserved = 0 AND status != 'confirmed'",
                    (schedule_id, role.key),
                )
            }
            all_rows = [
                r["id"] for r in c.execute(
                    "SELECT id FROM assignments WHERE schedule_id = ? AND role = ? "
                    "AND kind = 'responsible' ORDER BY (reserved = 0), (status != 'confirmed'), slot DESC",
                    (schedule_id, role.key),
                )
            ]
            _delete_assignments_by_ids(c, [i for i in all_rows[role.slots:] if i in unprotected])


def prune_excess_trainees(schedule_id: int, leads_by_role: dict[str, int]):
    """Оставить стажёров по числу мест под ответственных, не удаляя confirmed/бронь/ручных."""
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        roles = {
            r["role"] for r in c.execute(
                "SELECT DISTINCT role FROM assignments WHERE schedule_id = ? AND kind = 'trainee'",
                (schedule_id,),
            )
        }
        for role_key in roles | set(leads_by_role):
            leads = max(0, leads_by_role.get(role_key, 0))
            unprotected = {
                r["id"] for r in c.execute(
                    "SELECT id FROM assignments WHERE schedule_id = ? AND role = ? "
                    "AND kind = 'trainee' AND reserved = 0 AND status != 'confirmed' "
                    "AND source = 'auto'",
                    (schedule_id, role_key),
                )
            }
            keepable = [
                r["id"] for r in c.execute(
                    "SELECT id FROM assignments WHERE schedule_id = ? AND role = ? "
                    "AND kind = 'trainee' ORDER BY (reserved = 0), (status != 'confirmed'), "
                    "(source != 'curator'), slot",
                    (schedule_id, role_key),
                )
            ]
            _delete_assignments_by_ids(c, [i for i in keepable[leads:] if i in unprotected])


def set_assignment_status(assignment_id: int, status: str):
    with conn() as c:
        c.execute("UPDATE assignments SET status = ? WHERE id = ?", (status, assignment_id))


def prune_trainees(schedule_id: int, keep_confirmed: bool):
    """Убрать незаданные автоматические назначения стажёров перед повторным подбором.

    Заданные (asked_at) и ручные строки сохраняются с их id: по старым кнопкам
    в Telegram человек всё ещё должен попасть в своё назначение.
    """
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        cond = (
            "AND reserved = 0 AND status != 'confirmed' AND source = 'auto' AND asked_at IS NULL"
            if keep_confirmed else
            "AND reserved = 0 AND source = 'auto' AND status != 'confirmed'"
        )
        rows = c.execute(
            f"SELECT id FROM assignments WHERE schedule_id = ? AND kind = 'trainee' {cond}",
            (schedule_id,),
        ).fetchall()
        _delete_assignments_by_ids(c, [r["id"] for r in rows])


def sync_draft_assignments(schedule_id: int, desired: list[dict]) -> list[dict]:
    """Одна транзакция пересборки слотов без смены id у сохраняемых назначений.

    desired: словари с ключами role, slot, person_id, status, kind, reserved, source.
    Строки, чьих ключей (role, kind, slot) нет в desired, удаляются (кроме брони).
    Возвращает вытесненные из слотов старые записи (с tg_id/message_id для снятия кнопок).
    """
    removed_people: list[dict] = []
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        existing = {
            (r["role"], r["kind"], r["slot"]): r
            for r in c.execute(
                "SELECT a.*, s.date, s.team_id, p.name, p.username, p.tg_id "
                "FROM assignments a JOIN schedules s ON s.id = a.schedule_id "
                "LEFT JOIN people p ON p.id = a.person_id WHERE a.schedule_id = ?",
                (schedule_id,),
            )
        }
        wanted = {(d["role"], d["kind"], d["slot"]) for d in desired}
        deleted_rows = [
            r for key, r in existing.items()
            if key not in wanted and not r["reserved"]
        ]
        _delete_assignments_by_ids(c, [r["id"] for r in deleted_rows])
        for d in desired:
            old = existing.get((d["role"], d["kind"], d["slot"]))
            if (old and old["person_id"] and old["person_id"] != d.get("person_id")
                    and d.get("status") == "confirmed"):
                c.execute(
                    "UPDATE polls SET status = 'closed' WHERE assignment_id = ? AND status = 'pending' AND person_id != ?",
                    (old["id"], d.get("person_id")),
                )
        removed_people.extend(dict(r) for r in deleted_rows if r["person_id"])
        for d in desired:
            key = (d["role"], d["kind"], d["slot"])
            old = existing.get(key)
            if old and old["person_id"] and old["person_id"] != d.get("person_id"):
                removed_people.append(dict(old))
            status = d["status"]
            if old and old["person_id"] == d.get("person_id") and old["status"] == "confirmed":
                status = "confirmed"
            c.execute(
                """INSERT INTO assignments (
                       schedule_id, role, slot, person_id, status, reserved, kind, source
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(schedule_id, role, kind, slot) DO UPDATE SET
                       person_id = excluded.person_id,
                       status = excluded.status,
                       reserved = excluded.reserved,
                       source = excluded.source,
                       asked_at = CASE WHEN person_id = excluded.person_id THEN asked_at ELSE NULL END,
                       reminded_at = CASE WHEN person_id = excluded.person_id
                           THEN reminded_at ELSE NULL END,
                       remind_count = CASE WHEN person_id = excluded.person_id
                           THEN remind_count ELSE 0 END,
                       message_id = CASE WHEN person_id = excluded.person_id
                           THEN message_id ELSE NULL END,
                       escalated_at = CASE WHEN person_id = excluded.person_id
                           THEN escalated_at ELSE NULL END""",
                (schedule_id, d["role"], d["slot"], d.get("person_id"), status,
                 int(d.get("reserved", False)), d["kind"], d.get("source", "auto")),
            )
    return removed_people


def place_person(
    schedule_id: int, role: str, slot: int, person_id: Optional[int], status: str,
    kind: str = "responsible", reserved: bool = False, source: str = "curator",
) -> dict:
    """Атомарно записать человека в конкретный слот, сохранив id строки и бронь.

    Возвращает id назначения, прежнего человека слота и его message_id в ЛС.
    Перемещение человека с других слотов выполняет вызывающий явно.
    """
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT * FROM assignments WHERE schedule_id = ? AND role = ? AND kind = ? AND slot = ?",
            (schedule_id, role, kind, slot),
        ).fetchone()
        prev = dict(row) if row else None
        closed_polls = []
        if person_id is not None and status == "confirmed" and prev and prev["person_id"] != person_id:
            for cp in c.execute(
                "SELECT * FROM polls WHERE assignment_id = ? AND status = 'pending' AND person_id != ?",
                (row["id"], person_id),
            ).fetchall():
                closed_polls.append(dict(cp))
            c.execute(
                "UPDATE polls SET status = 'closed' WHERE assignment_id = ? AND status = 'pending' AND person_id != ?",
                (row["id"], person_id),
            )
        if row is None:
            cur = c.execute(
                "INSERT INTO assignments (schedule_id, role, slot, person_id, status, reserved, kind, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (schedule_id, role, slot, person_id, status, int(reserved), kind, source),
            )
            aid = cur.lastrowid
        else:
            aid = row["id"]
            same_person = row["person_id"] == person_id
            c.execute(
                """UPDATE assignments SET person_id = ?, status = ?, reserved = ?, source = ?,
                       asked_at = CASE WHEN ? THEN asked_at ELSE NULL END,
                       reminded_at = CASE WHEN ? THEN reminded_at ELSE NULL END,
                       remind_count = CASE WHEN ? THEN remind_count ELSE 0 END,
                       message_id = CASE WHEN ? THEN message_id ELSE NULL END,
                       escalated_at = CASE WHEN ? THEN escalated_at ELSE NULL END
                   WHERE id = ?""",
                (person_id, status, int(reserved), source,
                 same_person, same_person, same_person, same_person, same_person, aid),
            )
        c.execute("DELETE FROM deferred_questions WHERE assignment_id = ?", (aid,))
    return {"id": aid, "previous_person_id": prev["person_id"] if prev else None, "previous": prev, "closed_polls": closed_polls}


def update_published_snapshot(schedule_id: int, snapshot: str):
    with conn() as c:
        c.execute(
            "UPDATE schedules SET published_snapshot = ? WHERE id = ?",
            (snapshot, schedule_id),
        )


def vacate_assignment(assignment_id: int):
    with conn() as c:
        row = c.execute("SELECT * FROM assignments WHERE id = ?", (assignment_id,)).fetchone()
        if row:
            c.execute(
                """UPDATE assignments SET person_id = NULL, status = 'vacant', reserved = 0,
                       asked_at = NULL, reminded_at = NULL, remind_count = 0,
                       message_id = NULL, escalated_at = NULL
                   WHERE id = ?""",
                (assignment_id,),
            )
        c.execute("DELETE FROM deferred_questions WHERE assignment_id = ?", (assignment_id,))
    return dict(row) if row else None


def next_free_slot(schedule_id: int, role: str, kind: str = "responsible") -> int:
    with conn() as c:
        used = {
            r["slot"] for r in c.execute(
                "SELECT slot FROM assignments WHERE schedule_id = ? AND role = ? AND kind = ?",
                (schedule_id, role, kind),
            )
        }
    slot = 0
    while slot in used:
        slot += 1
    return slot


def mark_asked(
    assignment_id: int, when: str, message_id: Optional[int] = None,
    expected_person_id: Optional[int] = None,
) -> bool:
    """После сетевой отправки записать отметку только в тот же ещё ожидающий слот."""
    with conn() as c:
        if expected_person_id is None:
            result = c.execute(
                """UPDATE assignments
                   SET asked_at = ?, reminded_at = NULL, remind_count = 0,
                       message_id = coalesce(?, message_id), escalated_at = NULL
                   WHERE id = ?""",
                (when, message_id, assignment_id),
            )
        else:
            result = c.execute(
                """UPDATE assignments
                   SET asked_at = ?, reminded_at = NULL, remind_count = 0,
                       message_id = coalesce(?, message_id), escalated_at = NULL
                   WHERE id = ? AND person_id = ? AND status = 'pending' AND asked_at IS NULL""",
                (when, message_id, assignment_id, expected_person_id),
            )
        return result.rowcount > 0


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
               WHERE a.schedule_id = ? ORDER BY
                 COALESCE((SELECT sort_order FROM roles r
                           WHERE r.team_id = s.team_id AND r.key = a.role), 9999),
                 a.kind, a.slot""",
            (schedule_id,),
        ).fetchall()


def busy_people(schedule_id: int) -> set[int]:
    """Кто уже занят в основных (не combine) ролях на эту дату."""
    with conn() as c:
        rows = c.execute(
            """SELECT person_id FROM assignments a
               WHERE schedule_id = ? AND person_id IS NOT NULL
                 AND status IN ('pending', 'confirmed')
                 AND a.role NOT IN (SELECT r.key FROM roles r JOIN schedules s ON s.team_id = r.team_id
                                    WHERE s.id = ? AND r.key = a.role AND r.combine = 1)""",
            (schedule_id, schedule_id),
        ).fetchall()
        return {r["person_id"] for r in rows}




def add_decline(schedule_id: int, person_id: int, role: str):
    """Отказ живёт отдельно от назначения — слот может быть перезаписан заменой."""
    with conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO declines (schedule_id, person_id, role) VALUES (?, ?, ?)",
            (schedule_id, person_id, role),
        )


def remove_decline(schedule_id: int, person_id: int, role: Optional[str] = None):
    """Снять запись об отказе (например, когда куратор вручную перекрыл отказ)."""
    with conn() as c:
        if role is None:
            c.execute(
                "DELETE FROM declines WHERE schedule_id = ? AND person_id = ?",
                (schedule_id, person_id),
            )
            c.execute(
                "DELETE FROM signals WHERE kind = 'decline' AND person_id = ? AND date = "
                "(SELECT date FROM schedules WHERE id = ?)",
                (person_id, schedule_id),
            )
        else:
            c.execute(
                "DELETE FROM declines WHERE schedule_id = ? AND person_id = ? AND role = ?",
                (schedule_id, person_id, role),
            )
            c.execute(
                "DELETE FROM signals WHERE kind = 'decline' AND person_id = ? AND role = ? "
                "AND date = (SELECT date FROM schedules WHERE id = ?)",
                (person_id, role, schedule_id),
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
    """Итоги команды за период по опубликованным расписаниям и обычным ролям."""
    with conn() as c:
        schedules = c.execute(
            "SELECT COUNT(*) AS n FROM schedules WHERE team_id = ? AND date BETWEEN ? AND ? AND status = 'published'",
            (team_id, first, last),
        ).fetchone()["n"]
        served = c.execute(
            """SELECT a.person_id, p.name, COUNT(DISTINCT s.id) AS n
               FROM assignments a JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ? AND s.status = 'published'
                 AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                 AND a.status = 'confirmed' AND a.person_id IS NOT NULL
               GROUP BY a.person_id ORDER BY n DESC, p.name""",
            (team_id, first, last),
        ).fetchall()
        declined = c.execute(
            """SELECT d.person_id, p.name, COUNT(*) AS n
               FROM declines d JOIN schedules s ON s.id = d.schedule_id
               JOIN people p ON p.id = d.person_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ?
               GROUP BY d.person_id ORDER BY n DESC, p.name""",
            (team_id, first, last),
        ).fetchall()
        not_served = c.execute(
            """SELECT sig.person_id, p.name, COUNT(*) AS n
               FROM signals sig
               JOIN people p ON p.id = sig.person_id
               JOIN schedules s ON s.team_id = p.team_id AND s.date = sig.date AND s.status = 'published'
               WHERE sig.kind = 'not_served' AND sig.date BETWEEN ? AND ?
                 AND sig.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
               GROUP BY sig.person_id ORDER BY n DESC, p.name""",
            (first, last),
        ).fetchall()
        vacant = c.execute(
            """SELECT COUNT(*) AS n FROM assignments a JOIN schedules s ON s.id = a.schedule_id
               WHERE s.team_id = ? AND s.date BETWEEN ? AND ? AND s.status = 'published'
                 AND a.role NOT IN (SELECT r.key FROM roles r WHERE r.team_id = s.team_id AND r.combine = 1)
                 AND a.status = 'vacant'""",
            (team_id, first, last),
        ).fetchone()["n"]
        active = c.execute(
            "SELECT id, name FROM people WHERE team_id = ? AND active = 1 ORDER BY name", (team_id,),
        ).fetchall()
    served_ids = {r["person_id"] for r in served}
    return {
        "schedules": schedules, "served": served, "declined": declined, "not_served": not_served, "vacant": vacant,
        "unserved": [r["name"] for r in active if r["id"] not in served_ids],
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


def set_poll_message(poll_id: int, message_id: int, only_pending: bool = False) -> bool:
    with conn() as c:
        result = c.execute(
            "UPDATE polls SET message_id = ? WHERE id = ? AND (? = 0 OR status = 'pending')",
            (message_id, poll_id, int(only_pending)),
        )
        return result.rowcount > 0


def poll_message_in_use(poll_id: int, tg_id: int, message_id: int) -> bool:
    """Не удалять общее напоминание, пока в нём есть другие открытые вопросы."""
    with conn() as c:
        row = c.execute(
            """SELECT 1 FROM polls q JOIN people p ON p.id = q.person_id
               WHERE q.id != ? AND p.tg_id = ? AND q.reminder_message_id = ? AND q.status = 'pending'
               LIMIT 1""",
            (poll_id, tg_id, message_id),
        ).fetchone()
        return row is not None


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


def upcoming_assignments_for_tg(tg_id: int, today: str) -> list[sqlite3.Row]:
    """Будущие служения человека."""
    with conn() as c:
        return c.execute(
            """SELECT a.id, a.role, a.status, s.date, s.team_id
               FROM assignments a
               JOIN schedules s ON s.id = a.schedule_id
               JOIN people p ON p.id = a.person_id
               WHERE p.tg_id = ? AND s.date >= ?
                 AND a.status IN ('pending', 'confirmed')
               ORDER BY s.date, a.role""",
            (tg_id, today),
        ).fetchall()


def main_service_day(team_id: int) -> int:
    days = service_days(team_id)
    return days[0] if days else 6


def set_main_service_day(team_id: int, weekday: int):
    if not 0 <= weekday <= 6:
        raise ValueError("День недели от 0 до 6")
    set_setting(team_id, "service_days", str(weekday))
