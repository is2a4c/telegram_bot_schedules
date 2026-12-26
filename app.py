"""Экземпляры Bot, Dispatcher и общие Telegram-объекты без бизнес-логики."""
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.utils.token import TokenValidationError
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

from config import BOT_TOKEN, HEARTBEAT_FILE, PROXY_URL, REQUEST_TIMEOUT

session = AiohttpSession(timeout=REQUEST_TIMEOUT, proxy=PROXY_URL or None)
try:
    bot = Bot(BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
except TokenValidationError:
    raise SystemExit(
        "Не задан корректный BOT_TOKEN: проверь переменную BOT_TOKEN в .env "
        "(только сам токен, без пробелов, кавычек и комментариев)."
    ) from None

dp = Dispatcher()

BOT_USERNAME = ""

HEARTBEAT = Path(HEARTBEAT_FILE)

CANT_SERVE = "❌ Не смогу"
PERSON_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=CANT_SERVE)]], resize_keyboard=True
)
