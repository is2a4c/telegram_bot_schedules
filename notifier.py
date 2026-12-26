"""Базовые уведомления кураторам и участникам без зависимости от сценариев назначений."""
import asyncio
import logging
from typing import Optional

import config
import db
from access import esc
from app import bot
from aiogram.exceptions import (
    TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError,
)

log = logging.getLogger("media_bot")


async def send_with_retry(chat_id, text: str, **kwargs):
    """Отправить сообщение с учётом flood control (429) и кратких сбоев сети/Telegram."""
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return await bot.send_message(chat_id, text, **kwargs)
        except TelegramRetryAfter as e:
            last_exc = e
            await asyncio.sleep(min(30.0, float(e.retry_after) + 0.3))
        except (TelegramNetworkError, TelegramServerError) as e:
            last_exc = e
            if attempt < 2:
                await asyncio.sleep(1.0 * (attempt + 1))
        except TelegramForbiddenError:
            raise
    raise last_exc if last_exc else RuntimeError("сообщение не отправлено")


async def notify_team(
    team_id: int, text: str, markup=None, role: Optional[str] = None
) -> int:
    """Написать куратору команды и суперадминам (и кураторам роли), не роняя рассылку на одном."""
    team = db.get_team(team_id)
    recipients = set(config.ADMINS)
    if team and team["curator_tg_id"]:
        recipients.add(team["curator_tg_id"])
    if role:
        recipients.update(db.role_curators(team_id, role))
    delivered = 0
    for admin_id in recipients:
        try:
            await send_with_retry(admin_id, text, reply_markup=markup)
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


async def _notify_person(person_id: int, text: str, reply_markup=None, parse_mode=None) -> bool:
    person = db.get_person(person_id)
    if not person or not person["tg_id"]:
        return False
    kwargs = {"reply_markup": reply_markup}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    try:
        await send_with_retry(person["tg_id"], text, **kwargs)
        return True
    except Exception as e:
        log.warning("не отправил уведомление %s: %s", person_id, e)
        return False
