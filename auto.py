"""Автопилот: сам собирает расписание к нужному дню, рассылает вопросы и публикует."""
import logging
from datetime import date as date_cls, datetime, timedelta

import db
import scheduler

log = logging.getLogger("media_bot.auto")


def _hours_left(iso: str) -> float:
    start = datetime.combine(date_cls.fromisoformat(iso), datetime.min.time())
    return (start - datetime.now()).total_seconds() / 3600


async def create_due_schedules() -> list:
    """Собрать расписания на ближайшие служения и разослать вопросы."""
    from bot import ask_person, notify_admins

    lead = db.get_int("lead_days")
    days = db.service_days()
    today = date_cls.today()
    created = []

    for shift in range(0, lead + 1):
        d = today + timedelta(days=shift)
        if d.weekday() not in days:
            continue
        iso = d.isoformat()
        existing = db.get_schedule(iso)
        if existing and existing["status"] != "draft":
            continue          # уже опрашиваем или опубликовано — не вмешиваемся
        # черновик мог быть собран заранее руками: тогда просто рассылаем вопросы
        schedule_id = existing["id"] if existing else scheduler.build_draft(iso)
        asked = 0
        for a in db.assignments_of(schedule_id):
            if a["status"] == "pending" and a["person_id"]:
                if await ask_person(a["id"]):
                    asked += 1
        db.set_schedule_status(schedule_id, "polling")
        created.append(iso)
        what = "Собрал расписание" if not existing else "Разослал вопросы по расписанию"
        gaps = [a for a in db.assignments_of(schedule_id) if a["status"] == "vacant"]
        tail = f"\n⚠️ Незакрытых служений: {len(gaps)}" if gaps else ""
        from bot import esc
        await notify_admins(
            f"🤖 {what} на {scheduler.human_date(iso)} — "
            f"спросил {asked} чел.{tail}\n\n"
            f"<pre>{esc(scheduler.render(schedule_id, draft=True))}</pre>"
        )
    return created


async def publish_due() -> list:
    """Опубликовать то, что вот-вот начнётся (или попросить админа нажать кнопку)."""
    from bot import bot, notify_admins
    import keyboards as kb

    hours = db.get_int("publish_hours")
    auto_publish = db.get_flag("auto_publish")
    chat = db.get_setting("publish_chat")
    done = []

    for s in db.schedules_from(date_cls.today().isoformat()):
        if s["status"] == "published":
            continue
        if _hours_left(s["date"]) > hours:
            continue
        text = scheduler.render(s["id"], draft=False)
        if auto_publish and chat:
            try:
                await bot.send_message(chat, text, parse_mode=None)
            except Exception as e:
                # не долбим админа каждые полчаса: помечаем и просим нажать кнопку
                log.warning("не смог опубликовать: %s", e)
                if s["status"] != "ready":
                    db.set_schedule_status(s["id"], "ready")
                    await notify_admins(
                        f"⚠️ Не смог отправить расписание на "
                        f"{scheduler.human_date(s['date'])} в чат: {e}",
                        markup=kb.publish_prompt(s["date"]),
                    )
                continue
            db.set_schedule_status(s["id"], "published")
            done.append(s["date"])
            await notify_admins(f"🤖 Опубликовал расписание на {scheduler.human_date(s['date'])}.")
        elif s["status"] != "ready":
            db.set_schedule_status(s["id"], "ready")
            done.append(s["date"])
            from bot import esc
            silent = [
                esc(a["name"]) for a in db.assignments_of(s["id"]) if a["status"] == "pending"
            ]
            tail = "\n\nЕщё не ответили: " + ", ".join(silent) if silent else ""
            await notify_admins(
                f"🤖 Расписание на {scheduler.human_date(s['date'])} готово.{tail}"
                f"\n\n<pre>{esc(text)}</pre>"
            )
            from config import ADMINS
            for admin_id in ADMINS:
                try:
                    await bot.send_message(
                        admin_id, "Публикуем?", reply_markup=kb.publish_prompt(s["date"])
                    )
                except Exception as e:
                    log.warning("не отправил кнопку публикации %s: %s", admin_id, e)
    return done


async def tick():
    """Один проход автопилота."""
    if not db.get_flag("auto_enabled"):
        return
    await create_due_schedules()
    await publish_due()
