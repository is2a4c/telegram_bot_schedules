"""Первичное наполнение списка людей: python3 seed.py people.json ["Название команды"]

Без названия команды работает, только если команда в базе ровно одна
(обычный случай для одиночной установки) — иначе явно укажи, кого заполняем.
Команды с таким именем нет — создаст её с типовым набором ролей.
"""
import json
import sys
from typing import Optional

import db
from config import DEFAULT_ROLES


def _resolve_team(name: Optional[str]) -> int:
    teams = db.all_teams()
    if name:
        existing = next((t for t in teams if t["name"] == name), None)
        if existing:
            return existing["id"]
        team_id = db.create_team(name)
        for r in DEFAULT_ROLES:
            db.add_role(team_id, r.emoji, r.title, r.slots, r.plural, key=r.key, text_input=r.text_input)
        print(f"создана команда «{name}» (#{team_id}) с типовым набором ролей")
        return team_id
    if len(teams) == 1:
        return teams[0]["id"]
    if not teams:
        team_id = db.create_team("По умолчанию")
        for r in DEFAULT_ROLES:
            db.add_role(team_id, r.emoji, r.title, r.slots, r.plural, key=r.key, text_input=r.text_input)
        return team_id
    raise SystemExit(
        "Команд несколько — укажи, кого заполняем: python3 seed.py people.json \"Название\""
    )


def main(path: str, team_name: Optional[str]):
    db.init()
    team_id = _resolve_team(team_name)
    data = json.load(open(path, encoding="utf-8"))
    for item in data:
        skills = [(r.rstrip("?"), not r.endswith("?")) for r in item["roles"]]
        pid = db.add_person(team_id, item["name"], item.get("username"), skills)
        print(f"добавлен #{pid} {item['name']}")


if __name__ == "__main__":
    main(
        sys.argv[1] if len(sys.argv) > 1 else "people.json",
        sys.argv[2] if len(sys.argv) > 2 else None,
    )
