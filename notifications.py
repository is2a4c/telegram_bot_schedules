"""Общее дневное окно для исходящих вопросов и фоновых рассылок."""
from datetime import datetime
from zoneinfo import ZoneInfo

from config import (
    NOTIFICATION_TIMEZONE, NOTIFICATION_START_HOUR, NOTIFICATION_END_HOUR,
)


def local_now() -> datetime:
    """Текущее время в NOTIFICATION_TIMEZONE без tzinfo — единая точка отсчёта."""
    return datetime.now(ZoneInfo(NOTIFICATION_TIMEZONE)).replace(tzinfo=None)


def today_iso() -> str:
    return local_now().date().isoformat()


def sending_allowed(now: datetime | None = None) -> bool:
    """Окно рассылок в NOTIFICATION_TIMEZONE. Поддерживает окно через полночь.

    Если начало равно концу — считаем рассылку круглосуточно разрешённой.
    """
    tz = ZoneInfo(NOTIFICATION_TIMEZONE)
    if now is None:
        local = datetime.now(tz)
    elif now.tzinfo is None:
        local = now.replace(tzinfo=tz)
    else:
        local = now.astimezone(tz)
    start, end = NOTIFICATION_START_HOUR, NOTIFICATION_END_HOUR
    if start == end:
        return True
    if start < end:
        return start <= local.hour < end
    return local.hour >= start or local.hour < end
