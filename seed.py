"""Первичное наполнение списка людей: python3 seed.py people.json"""
import json
import sys

import db

def main(path: str):
    db.init()
    data = json.load(open(path, encoding="utf-8"))
    for item in data:
        skills = [(r.rstrip("?"), not r.endswith("?")) for r in item["roles"]]
        pid = db.add_person(item["name"], item.get("username"), skills)
        print(f"добавлен #{pid} {item['name']}")

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "people.json")
