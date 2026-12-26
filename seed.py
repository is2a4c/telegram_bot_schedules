"""Первичное наполнение списка людей: python3 seed.py people.json ["Название команды"] [--create]

Без названия команды работает, только если команда в базе ровно одна
(иначе создаёт «По умолчанию» при пустой базе или просит указать название).
Команда ищется по имени и при повторном запуске переиспользуется; человек
ищется внутри команды по нику (без учёта регистра) или tg_id и обновляется.
Суффикс «?» у ключа роли означает стажёра (trainee), без «?» — ответственного.
"""
import argparse
import json
from typing import Optional

import db
from config import DEFAULT_ROLES


def parse_roles(raw_roles, label: str) -> list[tuple[str, str]]:
    if not isinstance(raw_roles, list):
        raise SystemExit(f"У «{label}» поле roles должно быть списком ключей ролей")
    skills: list[tuple[str, str]] = []
    trainees: list[str] = []
    for raw in raw_roles:
        if not isinstance(raw, str) or not raw.rstrip("?").strip():
            raise SystemExit(f"У «{label}» некорректный ключ роли: {raw!r}")
        key = raw[:-1] if raw.endswith("?") else raw
        mastery = "trainee" if raw.endswith("?") else "responsible"
        if mastery == "trainee":
            trainees.append(key)
        skills = [(k, m) for k, m in skills if k != key]
        skills.append((key, mastery))
    if len(set(trainees)) > 1:
        raise SystemExit(
            f"У «{label}» несколько стажёрских ролей ({', '.join(trainees)}): "
            "оставь «?» только у одной роли"
        )
    return skills


def load_people(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except OSError as exc:
        raise SystemExit(f"Не удалось прочитать файл {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Некорректный JSON в {path}: {exc}") from exc
    if not isinstance(data, list):
        raise SystemExit(f"В {path} ожидается список людей")
    prepared = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            raise SystemExit(f"Запись #{i} в {path}: нужно непустое поле name")
        name = str(item["name"]).strip()
        raw_username = item.get("username")
        username = str(raw_username).strip().lstrip("@") if raw_username is not None else ""
        username = username or None
        skills = parse_roles(item.get("roles", []), name)
        tg_id = item.get("tg_id")
        if tg_id is not None:
            try:
                tg_id = int(tg_id)
            except (TypeError, ValueError) as exc:
                raise SystemExit(f"У «{name}» некорректный tg_id: {tg_id!r}") from exc
        prepared.append({"name": name, "username": username, "tg_id": tg_id, "skills": skills})
    return prepared


def _add_default_roles(team_id: int) -> None:
    existing = {r.key for r in db.roles_for_team(team_id)}
    for r in DEFAULT_ROLES:
        if r.key not in existing:
            db.add_role(team_id, r.emoji, r.title, r.slots, r.plural, key=r.key)


def _resolve_team(name: Optional[str], create: bool = False) -> int:
    teams = db.all_teams()
    if name:
        existing = next((t for t in teams if t["name"] == name), None)
        if existing:
            return existing["id"]
        team_id = db.create_team(name)
        _add_default_roles(team_id)
        suffix = " (флаг --create)" if create else ""
        print(f"создана команда «{name}» (#{team_id}) с типовым набором ролей{suffix}")
        return team_id
    if len(teams) == 1:
        return teams[0]["id"]
    if not teams:
        team_id = db.create_team("По умолчанию")
        _add_default_roles(team_id)
        return team_id
    raise SystemExit(
        "Команд несколько — укажи, кого заполняем: python3 seed.py people.json \"Название\""
    )


def apply_skills(person_id: int, skills: list[tuple[str, str]]) -> None:
    desired = dict(skills)
    for row in db.skills_of(person_id):
        if row["role"] not in desired:
            db.drop_skill(person_id, row["role"])
    for role, mastery in skills:
        if mastery == "responsible":
            db.set_skill(person_id, role, mastery)
    for role, mastery in skills:
        if mastery == "trainee":
            db.set_skill(person_id, role, mastery)


def main(path: str, team_name: Optional[str] = None, create: bool = False) -> int:
    people = load_people(path)
    db.init()
    team_id = _resolve_team(team_name, create=create)
    known_roles = {r.key for r in db.roles_for_team(team_id)}
    unknown = sorted({role for p in people for role, _ in p["skills"] if role not in known_roles})
    if unknown:
        raise SystemExit(
            f"В команде #{team_id} нет ролей: {', '.join(unknown)}. "
            f"Доступные роли: {', '.join(sorted(known_roles))}"
        )

    existing = db.all_people(team_id)
    by_username = {
        row["username"].lower(): row for row in existing if row["username"]
    }
    by_tg_id = {row["tg_id"]: row for row in existing if row["tg_id"] is not None}
    added = updated = 0
    for person in people:
        row = None
        if person["tg_id"] is not None:
            row = by_tg_id.get(person["tg_id"])
        if row is None and person["username"]:
            row = by_username.get(person["username"].lower())
        if row is None:
            pid = db.add_person(team_id, person["name"], person["username"], person["skills"])
            added += 1
            print(f"добавлен #{pid} {person['name']}")
        else:
            pid = row["id"]
            db.update_identity(pid, person["name"], person["username"])
            apply_skills(pid, person["skills"])
            updated += 1
            print(f"обновлён #{pid} {person['name']}")
    print(f"команда #{team_id}: добавлено {added}, обновлено {updated}")
    return team_id


def main_cli() -> None:
    parser = argparse.ArgumentParser(description="Загрузка людей команды из JSON")
    parser.add_argument("path", nargs="?", default="people.json")
    parser.add_argument("team_name", nargs="?", default=None)
    parser.add_argument("--create", action="store_true", help="разрешить создание новой команды")
    args = parser.parse_args()
    main(args.path, args.team_name, create=args.create)


if __name__ == "__main__":
    main_cli()
