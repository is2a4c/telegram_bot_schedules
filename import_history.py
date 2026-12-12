"""Разовый импорт: ники, служения и история расписаний за август."""
import db

# имя в боте -> (ник, основное служение)
PEOPLE = {
    "Анжелика":    ("anji_bannova", "director"),
    "Данил":       ("DDD76WWW",     "director"),
    "Данил Банов": ("bannov_danil", "camera"),
    "Даниэль":     ("Lonely_Rivers", "camera"),
    "Жорик":       ("lew48",        "camera"),
    "Михаил":      ("Eldrasil",     "sound"),
    "Миша":        ("Zxsfrog",      "words"),
    "Артемий":     ("artkoz",       "words"),
    "Матвей":      ("bot4e",        "words"),
}

# тех, чьих telegram id нет — заводим по нику, привяжутся на их «Старт»
BY_NICK_ONLY = {
    "Паша": ("is2a4c",       "sound"),
    "Влад": ("Vladislove48", "stream"),
}

# что было на самом деле: дата -> служение -> ники
HISTORY = {
    "2026-08-02": {
        "director": ["anji_bannova"],
        "camera": ["Lonely_Rivers", "bannov_danil"],
        "sound": ["is2a4c"],
        "words": ["artkoz"],
        "stream": ["Vladislove48"],
    },
    "2026-08-09": {
        "director": ["DDD76WWW"],
        "camera": ["Lonely_Rivers", "bannov_danil"],
        "sound": ["Eldrasil"],
        "words": ["Zxsfrog"],
        # трансляции в этот день не было
    },
    "2026-08-16": {
        "director": ["anji_bannova"],
        "camera": ["lew48", "bannov_danil"],
        "sound": ["Eldrasil"],
        "words": ["artkoz"],
        "stream": ["Vladislove48"],
    },
    "2026-08-23": {
        "director": ["DDD76WWW"],
        "camera": ["lew48", "bannov_danil"],
        "sound": ["is2a4c"],
        "words": ["bot4e"],
        "stream": ["Vladislove48"],
    },
}


def main():
    db.init()
    by_nick = {}

    with db.conn() as c:
        for name, (nick, _) in PEOPLE.items():
            row = c.execute("SELECT * FROM people WHERE name = ?", (name,)).fetchone()
            if not row:
                print(f"  ! в базе нет «{name}» — пропускаю")
                continue
            c.execute("UPDATE people SET username = ? WHERE id = ?", (nick, row["id"]))
            by_nick[nick] = row["id"]

    for name, (nick, _) in BY_NICK_ONLY.items():
        with db.conn() as c:
            row = c.execute(
                "SELECT * FROM people WHERE lower(username) = lower(?)", (nick,)
            ).fetchone()
        by_nick[nick] = row["id"] if row else db.add_person(name, nick, [])

    # служения — по тому, кто на чём реально служил
    for nick, pid in by_nick.items():
        for role in [r["role"] for r in db.skills_of(pid)]:
            db.drop_skill(pid, role)
    for name, (nick, role) in {**PEOPLE, **BY_NICK_ONLY}.items():
        if nick in by_nick:
            db.set_skill(by_nick[nick], role, "responsible")

    # история: расписания уже состоялись, все подтверждены
    for iso, roles in HISTORY.items():
        old = db.get_schedule(iso)
        if old:
            db.delete_schedule(old["id"])
        schedule_id = db.create_schedule(iso)
        for role, nicks in roles.items():
            for slot, nick in enumerate(nicks):
                db.put_assignment(schedule_id, role, slot, by_nick[nick], "confirmed")
        db.set_schedule_status(schedule_id, "published")
        print(f"  занёс {iso}: {sum(len(v) for v in roles.values())} чел.")

    print(f"\nлюдей в базе: {len(db.all_people())}")


if __name__ == "__main__":
    main()
