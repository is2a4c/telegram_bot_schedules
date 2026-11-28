"""Конфигурация бота: токен, админы, список служений."""
import os
from dataclasses import dataclass

BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# tg_id админов (через запятую в переменной окружения ADMINS). Хвост после «#»
# отбрасываем: systemd EnvironmentFile не срезает комментарии в конце строки.
ADMINS = {
    int(x)
    for x in os.getenv("ADMINS", "").split("#", 1)[0].replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}

# Чат/канал, куда публикуется готовое расписание (опционально)
PUBLISH_CHAT_ID = os.getenv("PUBLISH_CHAT_ID", "")

# MAX-бот: публикация постов с трансляциями. platform-api2.max.ru требует
# сертификат Минцифры; старый platform-api.max.ru работает с обычным TLS.
MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN", "")
MAX_CHANNEL_ID = os.getenv("MAX_CHANNEL_ID", "")
MAX_API_URL = os.getenv("MAX_API_URL", "https://platform-api.max.ru")
MAX_CA_FILE = os.getenv("MAX_CA_FILE", "")

# Вебхук MAX: если задан публичный HTTPS-URL (порт 443, без порта в URL),
# бот подписывается на обновления и принимает их локальным HTTP-сервером.
# Пусто — работает long polling.
MAX_WEBHOOK_URL = os.getenv("MAX_WEBHOOK_URL", "").strip()
MAX_WEBHOOK_HOST = (os.getenv("MAX_WEBHOOK_HOST", "") or "127.0.0.1").strip()
MAX_WEBHOOK_PORT = int(os.getenv("MAX_WEBHOOK_PORT", "") or "8081")
MAX_WEBHOOK_SECRET = os.getenv("MAX_WEBHOOK_SECRET", "").strip()
# Путь должен совпадать с тем, что отдаёт reverse proxy в публичном URL.
MAX_WEBHOOK_PATH = (os.getenv("MAX_WEBHOOK_PATH", "") or "/max/webhook").strip()
if not MAX_WEBHOOK_PATH.startswith("/"):
    MAX_WEBHOOK_PATH = "/" + MAX_WEBHOOK_PATH
MAX_WEBHOOK_PATH = MAX_WEBHOOK_PATH.rstrip("/") or "/max/webhook"

# Telegram-канал для тех же постов (необязательно: можно задать через /postchannel)
TG_POST_CHAT_ID = os.getenv("TG_POST_CHAT_ID", "")

DB_PATH = os.getenv("DB_PATH", "media_bot.db")

# Опциональный прокси для запросов к Telegram API (http://, https:// или socks5://
# host:port) — на случай, если сеть до api.telegram.org у хостинга нестабильна.
PROXY_URL = os.getenv("PROXY_URL", "")

# Через сколько часов молчания напомнить о вопросе
REMIND_AFTER_HOURS = max(24, float(os.getenv("REMIND_AFTER_HOURS", "24")))

# Сколько напоминаний отправлять максимум (потом зовём админа)
REMIND_MAX = int(os.getenv("REMIND_MAX", "1"))

# Окно автоматических сообщений, независимо от часового пояса сервера.
NOTIFICATION_TIMEZONE = os.getenv("NOTIFICATION_TIMEZONE", "Europe/Moscow")
NOTIFICATION_START_HOUR = int(os.getenv("NOTIFICATION_START_HOUR", "9"))
NOTIFICATION_END_HOUR = int(os.getenv("NOTIFICATION_END_HOUR", "21"))

# Как часто бот проверяет, кому пора напомнить (минуты)
REMIND_CHECK_MINUTES = float(os.getenv("REMIND_CHECK_MINUTES", "30"))

# За сколько минут до служения напомнить ответственному о незакрытом чек-листе
CHECKLIST_REMIND_MINUTES = int(os.getenv("CHECKLIST_REMIND_MINUTES", "60"))

# За сколько минут до служения позвать куратора, если чек-лист так и не закрыт
CHECKLIST_ESCALATE_MINUTES = int(os.getenv("CHECKLIST_ESCALATE_MINUTES", "15"))

# Через сколько минут после начала служения прислать куратору итог по чек-листу
CHECKLIST_REPORT_DELAY_MINUTES = int(os.getenv("CHECKLIST_REPORT_DELAY_MINUTES", "120"))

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

# Баллы: одно служение — один балл. Считаются за календарный месяц;
# чем больше баллов, тем ниже приоритет в этом месяце (мягкий приоритет).


@dataclass(frozen=True)
class Role:
    key: str        # внутренний ключ
    emoji: str      # эмодзи в расписании
    title: str      # как называется в расписании
    slots: int      # сколько человек нужно
    plural: str     # заголовок для нескольких человек
    # False (обычная роль) — кандидаты ищутся среди СВОБОДНЫХ в этот день.
    # True — наоборот, среди тех, кто и так уже занят другим служением в этот
    # день (например «уборка»: нет смысла звать того, кто в этот день и не
    # придёт на служение вовсе).
    pick_from_serving: bool = False
    # True — роль не заполняется из ростера/кандидатов вообще: куратор сам
    # вписывает свободный текст (например, имя лидера группы прославления,
    # которое меняется каждую неделю и не обязано быть в команде как человек
    # с логином в Telegram). Бот такую роль не спрашивает и не подтверждает.
    text_input: bool = False


# Типовой набор ролей медиа-служения — используется только чтобы (а) засеять
# роли команде «По умолчанию» при миграции со старой одиночной схемы, (б)
# предложить как стартовый набор при создании новой команды. Дальше роли —
# per-команда, живут в таблице `roles` (db.py), а не здесь.
DEFAULT_ROLES = [
    Role("director",  "🎙️", "Режиссура",  1, "Режиссура"),
    Role("camera",    "📹", "Оператор",   2, "Операторы"),
    Role("sound",     "🎧", "Звук",       1, "Звук"),
    Role("stream",    "🖥️", "Трансляция", 1, "Трансляция"),
    Role("worship",   "🎤", "Группа прославления", 1, "Группа прославления",
         text_input=True),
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
