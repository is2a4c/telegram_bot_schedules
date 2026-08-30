"""Конфигурация бота: токен, админы, список служений."""
import os
from dataclasses import dataclass

BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# tg_id админов (через запятую в переменной окружения ADMINS)
ADMINS = {int(x) for x in os.getenv("ADMINS", "").replace(" ", "").split(",") if x}

# Чат/канал, куда публикуется готовое расписание (опционально)
PUBLISH_CHAT_ID = os.getenv("PUBLISH_CHAT_ID", "")

DB_PATH = os.getenv("DB_PATH", "media_bot.db")

# Опциональный прокси для запросов к Telegram API (http://, https:// или socks5://
# host:port) — на случай, если сеть до api.telegram.org у хостинга нестабильна.
PROXY_URL = os.getenv("PROXY_URL", "")

# Через сколько часов молчания напомнить о вопросе
REMIND_AFTER_HOURS = float(os.getenv("REMIND_AFTER_HOURS", "6"))

# Сколько напоминаний отправлять максимум (потом зовём админа)
REMIND_MAX = int(os.getenv("REMIND_MAX", "2"))

# Как часто бот проверяет, кому пора напомнить (минуты)
REMIND_CHECK_MINUTES = float(os.getenv("REMIND_CHECK_MINUTES", "30"))

# Сколько секунд держать соединение long polling. Короче — меньше шансов,
# что провайдер оборвёт его на середине.
POLLING_TIMEOUT = int(os.getenv("POLLING_TIMEOUT", "15"))

# Таймаут обычного запроса к Telegram
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "25"))

# --- обучение на правках оператора ---
# Через сколько дней вес сигнала падает вдвое
LEARN_HALF_LIFE_DAYS = float(os.getenv("LEARN_HALF_LIFE_DAYS", "60"))

# Вклад каждого вида сигнала в предпочтение (в «условных служениях»)
LEARN_WEIGHTS = {
    "manual_add": 1.6,      # оператор сам поставил человека на роль
    "manual_remove": 1.6,   # оператор снял человека с роли
    "confirm": 0.15,        # человек подтвердил — мягкий плюс
    "decline": 0.8,         # человек отказался — минус на этот день недели
}

# Насколько сильно предпочтения могут перевесить равномерность нагрузки.
# 0 — учёбы нет, 1 — одно выученное предпочтение весит как одно служение.
LEARN_INFLUENCE = float(os.getenv("LEARN_INFLUENCE", "0.7"))

# Сколько последних расписаний учитывать при подсчёте нагрузки
HISTORY_DEPTH = int(os.getenv("HISTORY_DEPTH", "8"))


@dataclass(frozen=True)
class Role:
    key: str        # внутренний ключ
    emoji: str      # эмодзи в расписании
    title: str      # как называется в расписании
    slots: int      # сколько человек нужно
    plural: str     # заголовок для нескольких человек


# Типовой набор ролей медиа-служения — используется только чтобы (а) засеять
# роли команде «По умолчанию» при миграции со старой одиночной схемы, (б)
# предложить как стартовый набор при создании новой команды. Дальше роли —
# per-команда, живут в таблице `roles` (db.py), а не здесь.
DEFAULT_ROLES = [
    Role("director",  "🎙️", "Режиссура",  1, "Режиссура"),
    Role("camera",    "📹", "Оператор",   2, "Операторы"),
    Role("sound",     "🎧", "Звук",       1, "Звук"),
    Role("stream",    "🖥️", "Трансляция", 1, "Трансляция"),
    Role("words",     "🔠", "Слова",      1, "Слова"),
]

MONTHS_GEN = [
    "ЯНВАРЯ", "ФЕВРАЛЯ", "МАРТА", "АПРЕЛЯ", "МАЯ", "ИЮНЯ",
    "ИЮЛЯ", "АВГУСТА", "СЕНТЯБРЯ", "ОКТЯБРЯ", "НОЯБРЯ", "ДЕКАБРЯ",
]
