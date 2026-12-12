"""Базовые уведомления кураторам и участникам без зависимости от сценариев назначений."""
import logging
from typing import Optional

import config
import db
from access import esc
from app import bot

log = logging.getLogger("media_bot")

async def notify_team(
    team_id: int, text: str, markup=None, role: Optional[str] = None
) -> int:
    """Написать куратору команды и всем суперадминам (а если событие про
    конкретную роль — ещё и её кураторам); недоступность одного не мешает
    остальным. Возвращает число доставленных сообщений."""
    team = db.get_team(team_id)
    recipients = set(config.ADMINS)
    if team and team["curator_tg_id"]:
        recipients.add(team["curator_tg_id"])
    if role:
        recipients.update(db.role_curators(team_id, role))
    delivered = 0
    for admin_id in recipients:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup)
            delivered += 1
        except Exception as e:
            log.warning("не отправил %s: %s", admin_id, e)
    return delivered


def publish_kwargs(team_id: int) -> dict:
    """message_thread_id для publish_chat, если это конкретная тема форума."""
    thread_id = db.get_setting(team_id, "publish_thread_id")
    return {"message_thread_id": int(thread_id)} if thread_id else {}


def _person_display(person_id: int) -> str:
    person = db.get_person(person_id)
    if not person:
        return "бывший участник"
    if person["username"]:
        return f"{esc(person['name'])} (@{esc(person['username'])})"
    if person["tg_id"]:
        return f'<a href="tg://user?id={person["tg_id"]}">{esc(person["name"])}</a>'
    return esc(person["name"])


async def _notify_person(person_id: int, text: str, reply_markup=None):
    person = db.get_person(person_id)
    if not person or not person["tg_id"]:
        return
    try:
        await bot.send_message(person["tg_id"], text, reply_markup=reply_markup)
    except Exception as e:
        log.warning("не отправил уведомление %s: %s", person_id, e)
