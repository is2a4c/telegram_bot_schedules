"""Импорт истории расписаний из внешнего JSON в конкретную команду.

Пример формата:
{
  "people": [
    {"name": "Иван Пример", "username": "example_ivan", "roles": ["director", "camera?"]}
  ],
  "history": {
    "2026-08-02": {"director": ["example_ivan"]}
  }
}
Допустим и верхнеуровневый словарь {"ГГГГ-ММ-ДД": {"role": ["nick"]}} без people.
Без --overwrite существующее расписание команды за ту же дату не перезаписывается
и приводит к ошибке до начала записи; --overwrite разрешает удалить и пересоздать
его и привести навыки указанных людей к списку из JSON. Чужие команды не трогаются.
"""
import argparse
import datetime as dt
import json
from typing import Optional

import db
from seed import apply_skills, parse_roles


def _norm_nick(value) -> str:
    return str(value or "").strip().lstrip("@").lower()


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError as exc:
        raise SystemExit(f"Не удалось прочитать файл {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Некорректный JSON в {path}: {exc}") from exc
    if isinstance(data, dict) and ("history" in data or "people" in data):
        return data
    if isinstance(data, dict):
        return {"people": [], "history": data}
    raise SystemExit(f"В {path} ожидается объект с полями history и необязательным people")


def _resolve_team(team_id: Optional[int], team_name: Optional[str]) -> int:
    teams = db.all_teams()
    if team_id is not None:
        match = next((t for t in teams if t["id"] == int(team_id)), None)
        if match is None:
            raise SystemExit(f"Команда с id={team_id} не найдена в базе")
        return match["id"]
    if team_name:
        match = next(
            (t for t in teams if t["name"] == team_name or t["name"].lower() == team_name.lower()),
            None,
        )
        if match is None:
            raise SystemExit(f"Команда «{team_name}» не найдена в базе — создай её заранее")
        return match["id"]
    raise SystemExit("Укажи команду: --team-id ID или --team \"Название\"")


def _validate_payload(
    data: dict, team_id: int
) -> tuple[list[dict], dict[str, list[tuple[str, str, str]]]]:
    roles_by_key = {r.key: r for r in db.roles_for_team(team_id)}
    raw_people = data.get("people") or []
    raw_history = data.get("history") or {}
    if not isinstance(raw_people, list) or not isinstance(raw_history, dict):
        raise SystemExit("Поля people и history должны быть списком и объектом соответственно")

    people: list[dict] = []
    declared_nicks: set[str] = set()
    for item in raw_people:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise SystemExit("Каждый элемент people должен содержать непустое name")
        nick = _norm_nick(item.get("username"))
        if not nick:
            raise SystemExit(f"У «{item['name']}» в people нужен username для связи с историей")
        if nick in declared_nicks:
            raise SystemExit(f"Повторяющийся ник @{nick} в people")
        skills = parse_roles(item.get("roles", []), item["name"])
        unknown = [role for role, _ in skills if role not in roles_by_key]
        if unknown:
            raise SystemExit(f"У «{item['name']}» неизвестные роли команды: {', '.join(unknown)}")
        declared_nicks.add(nick)
        people.append({"name": str(item["name"]).strip(), "nick": nick, "skills": skills})

    history: dict[str, list[tuple[str, str, str]]] = {}
    for iso, roles_map in raw_history.items():
        try:
            parsed_date = dt.date.fromisoformat(iso)
        except (ValueError, TypeError) as exc:
            raise SystemExit(f"Некорректная дата в history: {iso!r} (нужен ГГГГ-ММ-ДД)") from exc
        if parsed_date.isoformat() != iso or not isinstance(roles_map, dict):
            raise SystemExit(f"Некорректная запись даты в history: {iso!r}")
        assignments: list[tuple[str, str, str]] = []
        for role_spec, nicks in roles_map.items():
            if not isinstance(nicks, list):
                raise SystemExit(f"Дата {iso}, роль {role_spec}: ожидается список ников")
            is_trainee = isinstance(role_spec, str) and role_spec.endswith("?")
            role_key = role_spec[:-1] if is_trainee else role_spec
            if role_key not in roles_by_key:
                raise SystemExit(f"Дата {iso}: неизвестная роль команды «{role_key}»")
            for raw_nick in nicks:
                nick = _norm_nick(raw_nick)
                if not nick:
                    raise SystemExit(f"Дата {iso}, роль {role_key}: пустой ник")
                kind = "trainee" if is_trainee else "responsible"
                assignments.append((role_key, nick, kind))
        history[iso] = assignments
    return people, history


def import_history(
    path: str,
    team_id: Optional[int] = None,
    team_name: Optional[str] = None,
    overwrite: bool = False,
) -> int:
    data = _load_json(path)
    db.init()
    resolved_team = _resolve_team(team_id, team_name)
    people, history = _validate_payload(data, resolved_team)

    existing = db.all_people(resolved_team)
    by_nick = {row["username"].lower(): row for row in existing if row["username"]}
    declared = {p["nick"] for p in people}
    missing = sorted({
        nick for entries in history.values() for _, nick, _ in entries
        if nick not in by_nick and nick not in declared
    })
    if missing:
        raise SystemExit(
            f"В команде #{resolved_team} не найдены ники из истории и нет их в people: "
            + ", ".join("@" + n for n in missing)
        )

    if not overwrite:
        busy_dates = [iso for iso in history if db.get_schedule(resolved_team, iso)]
        if busy_dates:
            raise SystemExit(
                "В команде уже есть расписания на даты: "
                + ", ".join(sorted(busy_dates))
                + ". Для перезаписи укажи --overwrite"
            )

    planned_ids: dict[str, int] = {}
    for person in people:
        row = by_nick.get(person["nick"])
        created = row is None
        if created:
            pid = db.add_person(resolved_team, person["name"], person["nick"], [])
        else:
            pid = row["id"]
        planned_ids[person["nick"]] = pid
        if overwrite or created:
            apply_skills(pid, person["skills"])
        else:
            for role_key, mastery in person["skills"]:
                db.set_skill(pid, role_key, mastery)

    for iso, entries in history.items():
        old = db.get_schedule(resolved_team, iso)
        if old is not None:
            db.delete_schedule(old["id"])
        schedule_id = db.create_schedule(resolved_team, iso)
        slot_by_role_kind: dict[tuple[str, str], int] = {}
        for role_key, nick, kind in entries:
            slot_key = (role_key, kind)
            slot = slot_by_role_kind.get(slot_key, 0)
            slot_by_role_kind[slot_key] = slot + 1
            pid = planned_ids.get(nick) or by_nick[nick]["id"]
            db.put_assignment(schedule_id, role_key, slot, pid, "confirmed", kind=kind, source="import")
        db.set_schedule_status(schedule_id, "published")
        print(f"занесена дата {iso}: назначений {len(entries)}")

    print(f"импорт завершён: команда #{resolved_team}, дат {len(history)}")
    return resolved_team


def main(
    path: Optional[str] = None,
    team_id: Optional[int] = None,
    team_name: Optional[str] = None,
    overwrite: bool = False,
) -> int:
    if path is None:
        raise SystemExit("Укажи путь к JSON-файлу истории и команду (--team-id или --team)")
    return import_history(path, team_id=team_id, team_name=team_name, overwrite=overwrite)


def main_cli() -> None:
    parser = argparse.ArgumentParser(description="Импорт истории расписаний команды из JSON")
    parser.add_argument("path", help="путь к JSON-файлу истории")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--team-id", type=int, help="ID команды в базе")
    group.add_argument("--team", dest="team_name", help="название существующей команды")
    parser.add_argument("--overwrite", action="store_true", help="перезаписывать существующие расписания")
    args = parser.parse_args()
    import_history(args.path, args.team_id, args.team_name, args.overwrite)


if __name__ == "__main__":
    main_cli()
