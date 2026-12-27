"""Конфигурация бота: токен, админы, список служений."""
import logging
import math
import os
import re
from dataclasses import dataclass
from typing import Optional, Union

log = logging.getLogger("config")


def _env_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip()
    if not (len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"')):
        value = re.sub(r"\s+#.*$", "", value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value


def _env_num(
    name: str,
    default: Union[int, float],
    cast: type = int,
    min_val: Optional[Union[int, float]] = None,
    max_val: Optional[Union[int, float]] = None,
) -> Union[int, float]:
    raw = _env_str(name)
    value = default
    if raw:
        try:
            parsed = cast(raw)
            if isinstance(parsed, float) and not math.isfinite(parsed):
                parsed = None
            if parsed is not None:
                value = parsed
        except (TypeError, ValueError):
            pass
    if min_val is not None and value < min_val:
        value = min_val
    if max_val is not None and value > max_val:
        value = max_val
    return value


BOT_TOKEN = _env_str("BOT_TOKEN")

# systemd EnvironmentFile не срезает inline-комментарии, _env_str делает это явно.
ADMINS = {
    int(x)
    for x in _env_str("ADMINS").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}

# Чат/канал, куда публикуется готовое расписание (опционально)
PUBLISH_CHAT_ID = _env_str("PUBLISH_CHAT_ID")

# MAX-бот: публикация постов с трансляциями. platform-api2.max.ru требует
# сертификат Минцифры; старый platform-api.max.ru работает с обычным TLS.
MAX_BOT_TOKEN = _env_str("MAX_BOT_TOKEN")
MAX_CHANNEL_ID = _env_str("MAX_CHANNEL_ID")
MAX_API_URL = _env_str("MAX_API_URL", "https://platform-api.max.ru") or "https://platform-api.max.ru"
MAX_CA_FILE = _env_str("MAX_CA_FILE")

# Вебхук MAX без секрета принимал бы чужие POST-запросы, поэтому URL без
# MAX_WEBHOOK_SECRET отключаем и остаёмся на long polling.
# Формат секрета задан MAX: 5–256 символов из [A-Za-z0-9_-], иначе подписка не пройдёт.
MAX_WEBHOOK_SECRET_RE = re.compile(r"[a-zA-Z0-9_-]{5,256}")
MAX_WEBHOOK_SECRET = _env_str("MAX_WEBHOOK_SECRET")
MAX_WEBHOOK_URL = _env_str("MAX_WEBHOOK_URL")
if MAX_WEBHOOK_URL:
    if not MAX_WEBHOOK_SECRET:
        log.warning("MAX_WEBHOOK_SECRET не задан — MAX_WEBHOOK_URL отключён, используется long polling")
        MAX_WEBHOOK_URL = ""
    elif not MAX_WEBHOOK_SECRET_RE.fullmatch(MAX_WEBHOOK_SECRET):
        log.warning(
            "MAX_WEBHOOK_SECRET не соответствует формату 5–256 символов [A-Za-z0-9_-] — "
            "MAX_WEBHOOK_URL отключён, используется long polling",
        )
        MAX_WEBHOOK_URL = ""
    elif len(MAX_WEBHOOK_SECRET) < 16:
        log.warning(
            "MAX_WEBHOOK_SECRET короче 16 символов — рекомендуется задать более длинный случайный секрет",
        )
MAX_WEBHOOK_HOST = _env_str("MAX_WEBHOOK_HOST", "127.0.0.1") or "127.0.0.1"
MAX_WEBHOOK_PORT = _env_num("MAX_WEBHOOK_PORT", 8081, int, 1, 65535)
# Путь должен совпадать с тем, что отдаёт reverse proxy в публичном URL.
MAX_WEBHOOK_PATH = _env_str("MAX_WEBHOOK_PATH", "/max/webhook") or "/max/webhook"
if not MAX_WEBHOOK_PATH.startswith("/"):
    MAX_WEBHOOK_PATH = "/" + MAX_WEBHOOK_PATH
MAX_WEBHOOK_PATH = MAX_WEBHOOK_PATH.rstrip("/") or "/max/webhook"

# Telegram-канал для тех же постов (необязательно: можно задать через /postchannel)
TG_POST_CHAT_ID = _env_str("TG_POST_CHAT_ID")

DB_PATH = _env_str("DB_PATH", "media_bot.db") or "media_bot.db"
HEARTBEAT_FILE = _env_str("HEARTBEAT_FILE", "/opt/media_bot/heartbeat") or "/opt/media_bot/heartbeat"

# Опциональный прокси для запросов к Telegram API (http://, https:// или socks5://
# host:port) — на случай, если сеть до api.telegram.org у хостинга нестабильна.
PROXY_URL = _env_str("PROXY_URL")

# Через сколько часов молчания напомнить о вопросе (минимум 0.5 ч)
REMIND_AFTER_HOURS = _env_num("REMIND_AFTER_HOURS", 24.0, float, 0.5)

# Сколько напоминаний отправлять максимум (потом зовём админа)
REMIND_MAX = _env_num("REMIND_MAX", 1, int, 0)

# Окно автоматических сообщений, независимо от часового пояса сервера.
NOTIFICATION_TIMEZONE = _env_str("NOTIFICATION_TIMEZONE", "Europe/Moscow") or "Europe/Moscow"
NOTIFICATION_START_HOUR = _env_num("NOTIFICATION_START_HOUR", 9, int, 0, 23)
NOTIFICATION_END_HOUR = _env_num("NOTIFICATION_END_HOUR", 21, int, 0, 24)

# Как часто бот проверяет, кому пора напомнить (минуты)
REMIND_CHECK_MINUTES = _env_num("REMIND_CHECK_MINUTES", 30.0, float, 0.5)
ASSIGNMENT_SILENCE_HOURS = _env_num("ASSIGNMENT_SILENCE_HOURS", 3.0, float, 0.05)

# Сколько секунд держать соединение long polling. Короче — меньше шансов,
# что провайдер оборвёт его на середине.
POLLING_TIMEOUT = _env_num("POLLING_TIMEOUT", 15, int, 1, 50)

# Таймаут обычного запроса к Telegram
REQUEST_TIMEOUT = _env_num("REQUEST_TIMEOUT", 25, int, 5)

# --- обучение на правках оператора ---
# Через сколько дней вес сигнала падает вдвое
LEARN_HALF_LIFE_DAYS = _env_num("LEARN_HALF_LIFE_DAYS", 60.0, float, 1.0)

# Вклад каждого вида сигнала в предпочтение (в «условных служениях»)
LEARN_WEIGHTS = {
    "manual_add": 1.6,      # оператор сам поставил человека на роль
    "manual_remove": 1.6,   # оператор снял человека с роли
    "confirm": 0.15,        # человек подтвердил — мягкий плюс
    "decline": 0.8,         # человек отказался — минус на этот день недели
}

# Насколько сильно предпочтения могут перевесить равномерность нагрузки.
# 0 — учёбы нет, 1 — одно выученное предпочтение весит как одно служение.
LEARN_INFLUENCE = _env_num("LEARN_INFLUENCE", 0.7, float)


@dataclass(frozen=True)
class Role:
    key: str
    emoji: str
    title: str
    slots: int
    plural: str
    combine: bool = False


# Типовой набор ролей медиа-служения — используется только чтобы (а) засеять
# роли команде «По умолчанию» при миграции со старой одиночной схемы, (б)
# предложить как стартовый набор при создании новой команды. Дальше роли —
# per-команда, живут в таблице `roles` (db.py), а не здесь.
# Типовой набор для CLI seed.py и миграции старых однокомандных баз; новые команды из бота создаются без ролей.
DEFAULT_ROLES = [
    Role("director",  "🎙️", "Режиссура",  1, "Режиссура"),
    Role("camera",    "📹", "Оператор",   2, "Операторы"),
    Role("sound",     "🎧", "Звук",       1, "Звук"),
    Role("stream",    "🖥️", "Трансляция", 1, "Трансляция"),
    Role("worship",   "🎤", "Группа прославления", 1, "Группа прославления"),
    Role("words",     "🔠", "Слова",      1, "Слова"),
]

MONTHS_GEN = [
    "ЯНВАРЯ", "ФЕВРАЛЯ", "МАРТА", "АПРЕЛЯ", "МАЯ", "ИЮНЯ",
    "ИЮЛЯ", "АВГУСТА", "СЕНТЯБРЯ", "ОКТЯБРЯ", "НОЯБРЯ", "ДЕКАБРЯ",
]

MONTHS_NOM = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]
