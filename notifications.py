"""Общее дневное окно для исходящих вопросов и фоновых рассылок."""
from datetime import datetime
from zoneinfo import ZoneInfo

from config import (
    NOTIFICATION_TIMEZONE, NOTIFICATION_START_HOUR, NOTIFICATION_END_HOUR,
)


def local_now() -> datetime:
    """Текущее время в NOTIFICATION_TIMEZONE без tzinfo — единая точка отсчёта."""
    return datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE)).replace(tzinfo=None)


def sending_allowed(now=None):
    local = (now or datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE))).astimezone(
        ZoneInfo(NOTIFICATION_TIMEZONE)
    )
    return NOTIFICATION_START_HOUR <= local.hour < NOTIFICATION_END_HOUR
