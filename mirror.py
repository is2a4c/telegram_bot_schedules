"""Автоматическое зеркалирование постов между Telegram-каналом и MAX-каналом.

Пост, опубликованный в одном канале, уходит в другой в том виде, в каком его
умеет принять целевая площадка: текст с разметкой, фото, видео, аудио, файлы,
стикеры, контакты, геолокация и кнопки-ссылки. Правила площадок уважаются:
подпись Telegram — 1024 символа, текст — 4096, MAX — 4000, скачать из Telegram
бот может файл до 20 МБ. Где формат не представим (например, опрос MAX),
пост деградирует до ближайшего читаемого вида, а не теряется целиком.

Собственные сообщения бота помечаются в `mirror_map`, поэтому зеркало не
зацикливается: пост из MAX не возвращается в MAX и наоборот.
"""
import asyncio
import hmac
import html
import ipaddress
import logging
import re
import socket
import time
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import web
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
)

import assignments
import config
import db
import max_post
from config import (
    MAX_API_URL,
    MAX_BOT_TOKEN,
    MAX_CA_FILE,
    MAX_CHANNEL_ID,
    MAX_WEBHOOK_HOST,
    MAX_WEBHOOK_PATH,
    MAX_WEBHOOK_PORT,
    MAX_WEBHOOK_SECRET,
    MAX_WEBHOOK_URL,
    TG_POST_CHAT_ID,
)

log = logging.getLogger(__name__)

TG_TEXT_LIMIT = 4096
TG_CAPTION_LIMIT = 1024
TG_MEDIA_GROUP_MAX = 10
TG_UPLOAD_LIMIT = 50 * 1024 * 1024
MAX_ALBUM_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_TEXT_LIMIT = 4000
MAX_KEYBOARD_ROW = 3
MAX_KEYBOARD_ROWS = 30
ALBUM_DEBOUNCE = 1.2

MAX_VIDEO_KEYS = ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240")
WEBHOOK_PATH = MAX_WEBHOOK_PATH
WEBHOOK_UPDATE_TYPES = ["message_created", "message_callback", "bot_added"]

PART_RETRY_DELAYS = (2.0, 5.0, 10.0)
UPDATE_RETRY_DELAYS = (1.0, 2.0, 4.0)

_recent = set()
_albums: dict = {}
_album_tasks: dict = {}
_bg_tasks: set[asyncio.Task] = set()
_inflight: dict[str, int] = {}
_tg_sending = 0
_last_cleanup = 0.0

_poll_running = False
_poll_task: Optional[asyncio.Task] = None
_channel_waiters: list[asyncio.Future] = []
_webhook_running = False
_max_bot_id: Optional[str] = None
_max_bot_id_attempt = 0.0
MAX_BOT_ID_RETRY_SEC = 300.0


# ---------- настройки ----------

def max_channel() -> str:
    return (db.get_app_setting("max_channel_id") or MAX_CHANNEL_ID).strip()


def tg_channel() -> str:
    return (db.get_app_setting("tg_post_chat_id") or TG_POST_CHAT_ID).strip()


def enabled() -> bool:
    """Зеркало включено. По умолчанию — как только настроены оба канала."""
    value = db.get_app_setting("mirror_enabled")
    if value == "":
        return bool(MAX_BOT_TOKEN and max_channel() and tg_channel())
    return value == "1"


def status_text() -> str:
    state = "включено" if enabled() else "выключено"
    transport = "вебхук" if webhook_running() else ("вебхук (запуск)" if webhook_mode() else "long polling")
    return (
        f"<b>Зеркало каналов: {state}</b>\n"
        f"Telegram: <code>{html.escape(tg_channel() or 'не настроен')}</code>\n"
        f"MAX: <code>{html.escape(max_channel() or 'не настроен')}</code>\n"
        f"Приём обновлений MAX: {transport}"
    )


def tg_post_key(chat_id, message_id) -> str:
    """message_id в Telegram уникален только внутри чата."""
    return f"{chat_id}:{message_id}"


def _tg_message_key(message) -> str:
    mid = getattr(message, "message_id", None)
    if mid is None:
        return ""
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = getattr(getattr(message, "chat", None), "id", "")
    return tg_post_key(chat_id, mid)


# ---------- фоновые задачи и уборка ----------

def _task_done(task: asyncio.Task) -> None:
    _bg_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.error("фоновая задача зеркала завершилась с ошибкой: %s", error,
                  exc_info=(type(error), error, error.__traceback__))


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_task_done)
    return task


async def shutdown() -> None:
    """Остановить внутренние задачи зеркала; runner.cleanup() остаётся вызывающему."""
    tasks = list(_bg_tasks)
    if _poll_task is not None and not _poll_task.done():
        tasks.append(_poll_task)
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    for fut in list(_channel_waiters):
        if not fut.done():
            fut.set_result(None)
    _channel_waiters.clear()
    _albums.clear()
    _album_tasks.clear()
    _inflight.clear()


def _maybe_cleanup() -> None:
    """Очистка mirror_map раз в сутки по wall-clock: monotonic зависит от аптайма ОС и на новом хосте мал."""
    global _last_cleanup
    now = time.time()
    if _last_cleanup and now - _last_cleanup < 86400:
        return
    _last_cleanup = now
    try:
        db.mirror_cleanup(90)
    except Exception as error:
        log.warning("не удалось очистить старый mirror_map: %s", error)


# ---------- защита от эха ----------

def _remember(target: str, target_id) -> None:
    target_id = str(target_id or "")
    if not target_id:
        return
    if len(_recent) > 2000:
        _recent.clear()
    _recent.add((target, target_id))


def ignore(target: str, target_id, source: str = "", source_id=None) -> None:
    """Пометить сообщение как созданное ботом — его не зеркалируем обратно."""
    target_id = str(target_id or "")
    if not target_id:
        return
    _remember(target, target_id)
    db.mirror_add(target, target_id, source, source_id)


def seen(target: str, target_id) -> bool:
    target_id = str(target_id or "")
    if not target_id:
        return False
    return (target, target_id) in _recent or db.mirror_known(target, target_id)


async def _send_max_tracked(client, chat_id, body: dict, source: str = "",
                            source_id=None) -> dict:
    """Отправка в MAX с per-channel inflight и записью mid до снятия счётчика."""
    key = str(chat_id)
    _inflight[key] = _inflight.get(key, 0) + 1
    try:
        payload = await client.send(chat_id, body)
        mid = max_post.message_id(payload)
        if mid:
            ignore("max", mid, source, source_id)
        return payload
    finally:
        left = _inflight.get(key, 1) - 1
        if left <= 0:
            _inflight.pop(key, None)
        else:
            _inflight[key] = left


# ---------- текст: Telegram HTML -> MAX HTML ----------

_MAX_TAGS = {
    "b", "strong", "i", "em", "s", "del", "u", "ins",
    "a", "pre", "code", "mark", "blockquote", "h1",
}
_TAG_RE = re.compile(r"<\s*(/?)\s*([a-zA-Z0-9-]+)([^>]*)>")
_HREF_RE = re.compile(r'href\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def tg_html_to_max(text: str) -> str:
    """Оставить только разметку, которую понимает MAX (format=html)."""
    text = text or ""
    dropped_anchor = [0]

    def replace(match):
        closing, tag, attrs = match.groups()
        tag = tag.lower()
        if tag in ("tg-emoji", "tg-spoiler", "span"):
            return ""
        if tag == "strike":
            tag = "s"
        if tag == "blockquote":
            return "</blockquote>" if closing else "<blockquote>"
        if tag not in _MAX_TAGS:
            return ""
        if tag == "a":
            if closing:
                if dropped_anchor[0]:
                    dropped_anchor[0] -= 1
                    return ""
                return "</a>"
            href = _HREF_RE.search(attrs or "")
            url = href.group(1).strip() if href else ""
            if not url or url.lower().startswith("tg://"):
                dropped_anchor[0] += 1
                return ""
            return f'<a href="{url}">'
        return f"</{tag}>" if closing else f"<{tag}>"

    return _TAG_RE.sub(replace, text).strip()


# ---------- текст: MAX markup -> Telegram HTML ----------

_MARKUP_TAGS = {
    "strong": ("<b>", "</b>"),
    "emphasized": ("<i>", "</i>"),
    "monospaced": ("<code>", "</code>"),
    "strikethrough": ("<s>", "</s>"),
    "underline": ("<u>", "</u>"),
    "quote": ("<blockquote>", "</blockquote>"),
    "heading": ("<b>", "</b>"),
    "highlighted": ("<b>", "</b>"),
}


def _utf16_index(text: str, offset: int) -> int:
    """Перевод смещения в UTF-16 (как его считает MAX) в индекс Python."""
    units = 0
    for index, char in enumerate(text):
        if units >= offset:
            return index
        units += 2 if ord(char) > 0xFFFF else 1
    return len(text)


def _utf16_length(text: str) -> int:
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _span_indices(text: str, start: int, end: int):
    start = max(0, int(start or 0))
    end = max(start, int(end or 0))
    if end <= _utf16_length(text):
        return _utf16_index(text, start), _utf16_index(text, end)
    if end <= len(text):
        return start, end
    return _utf16_index(text, start), len(text)


def _merge_same_tag_spans(spans: list) -> list:
    by_tag: dict = {}
    for start, end, open_tag, close_tag in spans:
        by_tag.setdefault((open_tag, close_tag), []).append((start, end))
    merged = []
    for (open_tag, close_tag), intervals in by_tag.items():
        intervals.sort()
        cur_start, cur_end = intervals[0]
        for start, end in intervals[1:]:
            if start <= cur_end:
                cur_end = max(cur_end, end)
            else:
                merged.append((cur_start, cur_end, open_tag, close_tag))
                cur_start, cur_end = start, end
        merged.append((cur_start, cur_end, open_tag, close_tag))
    return merged


def max_markup_to_html(text: str, markup) -> str:
    """Текст MAX + массив markup -> строка с HTML-тегами Telegram."""
    text = text or ""
    if not text:
        return ""
    spans = []
    for element in markup or []:
        if not isinstance(element, dict):
            continue
        kind = element.get("type")
        if kind == "link":
            url = element.get("url") or ""
            if not url or url.lower().startswith(("tg://", "max://")):
                continue
            open_tag = f'<a href="{html.escape(url, quote=True)}">'
            close_tag = "</a>"
        elif kind in _MARKUP_TAGS:
            open_tag, close_tag = _MARKUP_TAGS[kind]
        else:
            continue
        start, end = _span_indices(
            text, element.get("from", 0), int(element.get("from", 0)) + int(element.get("length", 0))
        )
        if end <= start:
            continue
        spans.append((start, end, open_tag, close_tag))

    if not spans:
        return html.escape(text, quote=False)

    spans = _merge_same_tag_spans(spans)
    spans.sort(key=lambda x: (x[0], -x[1], x[2]))
    check_stack = []
    for start, end, _open, _close in spans:
        while check_stack and check_stack[-1] <= start:
            check_stack.pop()
        if check_stack and end > check_stack[-1]:
            return html.escape(text, quote=False)
        check_stack.append(end)

    positions = sorted({0, len(text)} | {s for s, _, _, _ in spans} | {e for _, e, _, _ in spans})
    starts: dict[int, list[int]] = {}
    ends: dict[int, list[int]] = {}
    for index, (start, end, _open, _close) in enumerate(spans):
        starts.setdefault(start, []).append(index)
        ends.setdefault(end, []).append(index)

    parts: list[str] = []
    open_stack: list[int] = []
    for idx, position in enumerate(positions[:-1]):
        closing = sorted(ends.get(position, []), key=lambda i: -spans[i][0])
        for i in closing:
            if i not in open_stack:
                continue
            while open_stack:
                top = open_stack.pop()
                parts.append(spans[top][3])
                if top == i:
                    break
        for i in sorted(starts.get(position, []), key=lambda i: -spans[i][1]):
            parts.append(spans[i][2])
            open_stack.append(i)
        parts.append(html.escape(text[position:positions[idx + 1]], quote=False))
    parts.extend(spans[i][3] for i in reversed(open_stack))
    return "".join(parts)


def _tg_len(text: str) -> int:
    """Длина так, как её считает Telegram: в единицах UTF-16."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in (text or ""))


def split_chunks(text: str, limit: int):
    """Разбить текст на куски не длиннее limit, по возможности по переносам."""
    text = text or ""
    chunks = []
    while _tg_len(text) > limit:
        units, cut = 0, len(text)
        for index, char in enumerate(text):
            units += 2 if ord(char) > 0xFFFF else 1
            if units > limit:
                cut = index
                break
        preferred = text.rfind("\n", 0, cut)
        if preferred < cut // 2:
            preferred = text.rfind(" ", 0, cut)
        if preferred >= cut // 2:
            cut = preferred
        if cut <= 0:
            cut = 1
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n ")
    if text:
        chunks.append(text)
    return chunks or [""]


# ---------- Telegram отправка с ретраями и fallback разметки ----------

async def _tg_retry(func, *args, **kwargs):
    for attempt in range(3):
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter as error:
            if attempt >= 2:
                raise
            await asyncio.sleep(float(error.retry_after) + 0.5)


async def _tg_send_message(bot, chat_id, text_html, plain, markup=None):
    try:
        return await _tg_retry(bot.send_message, chat_id, text_html,
                               parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest as error:
        log.warning("Telegram отклонил HTML в сообщении (%s), отправляю без разметки", error)
        return await _tg_retry(bot.send_message, chat_id, plain or text_html,
                               parse_mode=None, reply_markup=markup)


async def _tg_send_media(send_func, chat_id, file, caption_html, caption_plain,
                         markup=None, **extra):
    kwargs = dict(caption=caption_html, parse_mode="HTML" if caption_html else None,
                  reply_markup=markup, **extra)
    try:
        return await _tg_retry(send_func, chat_id, file, **kwargs)
    except TelegramBadRequest as error:
        if not kwargs["parse_mode"]:
            raise
        log.warning("Telegram отклонил HTML в подписи (%s), отправляю без разметки", error)
        kwargs["caption"] = caption_plain or None
        kwargs["parse_mode"] = None
        return await _tg_retry(send_func, chat_id, file, **kwargs)


# ---------- вложения Telegram -> MAX ----------

def tg_media_spec(message):
    """Что пересылать из сообщения Telegram и как это загрузить в MAX."""
    photo = getattr(message, "photo", None)
    if photo:
        return {"category": "group", "upload": "image", "kind": "image",
                "file_id": photo[-1].file_id, "filename": "photo.jpg",
                "content_type": "image/jpeg"}
    video = getattr(message, "video", None)
    if video:
        return {"category": "group", "upload": "video", "kind": "video",
                "file_id": video.file_id, "filename": video.file_name or "video.mp4",
                "content_type": video.mime_type or "video/mp4"}
    animation = getattr(message, "animation", None)
    if animation:
        return {"category": "group", "upload": "video", "kind": "video",
                "file_id": animation.file_id, "filename": animation.file_name or "animation.mp4",
                "content_type": animation.mime_type or "video/mp4"}
    note = getattr(message, "video_note", None)
    if note:
        return {"category": "group", "upload": "video", "kind": "video",
                "file_id": note.file_id, "filename": "video_note.mp4",
                "content_type": "video/mp4"}
    audio = getattr(message, "audio", None)
    if audio:
        return {"category": "solo", "upload": "audio", "kind": "audio",
                "file_id": audio.file_id, "filename": audio.file_name or "audio.mp3",
                "content_type": audio.mime_type or "audio/mpeg", "fallback": "file"}
    voice = getattr(message, "voice", None)
    if voice:
        return {"category": "solo", "upload": "audio", "kind": "audio",
                "file_id": voice.file_id, "filename": "voice.ogg",
                "content_type": voice.mime_type or "audio/ogg", "fallback": "file"}
    document = getattr(message, "document", None)
    if document:
        return {"category": "solo", "upload": "file", "kind": "file",
                "file_id": document.file_id, "filename": document.file_name or "file.bin",
                "content_type": document.mime_type or "application/octet-stream"}
    sticker = getattr(message, "sticker", None)
    if sticker:
        return {"category": "solo", "upload": "image", "kind": "image",
                "file_id": sticker.file_id, "filename": "sticker.webp",
                "content_type": "image/webp", "fallback": "file"}
    return None


def tg_keyboard(message):
    """inline-кнопки-ссылки Telegram -> MAX inline_keyboard (до 3 ссылок в ряду)."""
    markup = getattr(message, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) if markup else None
    if not rows:
        return None
    flat = []
    for row in rows:
        for button in row:
            url = getattr(button, "url", None)
            text = (getattr(button, "text", "") or "").strip()
            if not url or not text or url.lower().startswith("tg://"):
                continue
            flat.append({"type": "link", "text": text[:128], "url": url[:2048]})
    if not flat:
        return None
    buttons = [flat[i:i + MAX_KEYBOARD_ROW] for i in range(0, len(flat), MAX_KEYBOARD_ROW)]
    return {"type": "inline_keyboard", "payload": {"buttons": buttons[:MAX_KEYBOARD_ROWS]}}


def _message_text(messages) -> str:
    for message in messages:
        text = getattr(message, "html_text", "") or ""
        if text.strip():
            return text
    return ""


def _plain_text(messages) -> str:
    for message in messages:
        text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
        if text.strip():
            return text
    return ""


def _service_text(message) -> str:
    poll = getattr(message, "poll", None)
    if poll:
        lines = [f"📊 {poll.question}"]
        lines.extend("• " + option.text for option in (poll.options or []))
        return "\n".join(lines)
    dice = getattr(message, "dice", None)
    if dice:
        return f"{dice.emoji} {dice.value}"
    return ""


def _location_attachment(message):
    venue = getattr(message, "venue", None)
    location = getattr(message, "location", None) or (venue.location if venue else None)
    if not location:
        return None
    return {"type": "location", "latitude": location.latitude,
            "longitude": location.longitude}


def _contact_attachment(message):
    contact = getattr(message, "contact", None)
    if not contact:
        return None
    name = " ".join(part for part in (contact.first_name, contact.last_name) if part)
    payload = {"name": name}
    if contact.phone_number:
        payload["vcf_phone"] = contact.phone_number
        payload["vcf_info"] = (
            "BEGIN:VCARD\nVERSION:3.0\n"
            f"FN:{name}\nTEL;TYPE=CELL:{contact.phone_number}\nEND:VCARD"
        )
    return {"type": "contact", "payload": payload}


async def _download_tg(bot, file_id: str):
    buffer = await bot.download(file_id)
    return buffer.read() if buffer else b""


async def _upload_tg(client, spec, data: bytes):
    upload_type = spec["upload"]
    try:
        token = await client.upload_media(
            data, upload_type, spec["filename"], spec["content_type"]
        )
    except max_post.MaxError:
        if not spec.get("fallback"):
            raise
        upload_type = spec["fallback"]
        token = await client.upload_media(
            data, upload_type, spec["filename"], spec["content_type"]
        )
    kind = spec["kind"] if upload_type == spec["upload"] else upload_type
    return {"type": kind, "payload": {"token": token}}


async def _tg_parts(bot, client, messages):
    """Собрать NewMessageBody-части для MAX из группы сообщений Telegram."""
    text_html = tg_html_to_max(_message_text(messages))
    plain = _plain_text(messages)
    keyboard = None
    group, solo = [], []
    extra_text = ""

    for message in messages:
        reply = getattr(message, "reply_to_message", None)
        if reply is not None:
            rtext = (getattr(reply, "text", None) or getattr(reply, "caption", None) or "").strip()
            first_line = rtext.splitlines()[0][:200] if rtext else ""
            if first_line:
                quote = f"В ответ на: {first_line}"
                plain = (quote + "\n\n" + plain).strip() if plain else quote
                quoted_html = html.escape(quote)
                text_html = (quoted_html + "\n\n" + text_html).strip() if text_html else quoted_html
            break

    for message in messages:
        keyboard = keyboard or tg_keyboard(message)
        spec = tg_media_spec(message)
        if spec:
            if spec["category"] == "group":
                group.append(spec)
            else:
                solo.append(spec)
            continue
        location = _location_attachment(message)
        if location:
            solo.append({"attachment": location})
            continue
        contact = _contact_attachment(message)
        if contact:
            solo.append({"attachment": contact})
            continue
        service = _service_text(message)
        if service:
            extra_text = (extra_text + "\n\n" + service).strip()

    if extra_text:
        escaped = html.escape(extra_text)
        text_html = (text_html + "\n\n" + escaped).strip() if text_html else escaped
        plain = (plain + "\n\n" + extra_text).strip() if plain else extra_text

    if _tg_len(plain) > MAX_TEXT_LIMIT or len(text_html) > MAX_TEXT_LIMIT:
        chunks = split_chunks(plain or text_html, MAX_TEXT_LIMIT)
        use_html = False
    else:
        chunks = [text_html] if text_html else []
        use_html = True

    group_attachments = []
    for spec in group:
        try:
            data = await _download_tg(bot, spec["file_id"])
            group_attachments.append(await _upload_tg(client, spec, data))
        except Exception as error:
            log.warning("не удалось переслать вложение %s в MAX: %s", spec.get("kind"), error)
    solo_attachments = []
    for item in solo:
        if "attachment" in item:
            solo_attachments.append(item["attachment"])
            continue
        try:
            data = await _download_tg(bot, item["file_id"])
            solo_attachments.append(await _upload_tg(client, item, data))
        except Exception as error:
            log.warning("не удалось переслать вложение %s в MAX: %s", item.get("kind"), error)

    parts = []
    for start in range(0, len(group_attachments), TG_MEDIA_GROUP_MAX):
        part: dict = {
            "attachments": group_attachments[start:start + TG_MEDIA_GROUP_MAX]
        }
        if not parts and chunks:
            part["text"] = chunks.pop(0)
        if not parts and keyboard:
            part["attachments"].append(keyboard)
            keyboard = None
        parts.append(part)

    # Аудио, файлы и стикеры MAX принимает только поодиночке; клавиатуру
    # к такому вложению добавить нельзя — она уходит отдельным сообщением.
    for attachment in solo_attachments:
        part = {"attachments": [attachment]}
        if chunks:
            part["text"] = chunks.pop(0)
        parts.append(part)

    if keyboard:
        part = {"attachments": [keyboard]}
        if chunks:
            part["text"] = chunks.pop(0)
        parts.append(part)

    for chunk in chunks:
        parts.append({"text": chunk})
    return parts, use_html


def _part_without_keyboard(part: dict) -> Optional[dict]:
    attachments = part.get("attachments") or []
    kb = next((a for a in attachments if isinstance(a, dict)
               and a.get("type") == "inline_keyboard"), None)
    if not kb:
        return None
    buttons = ((kb.get("payload") or {}).get("buttons")) or []
    urls = []
    for row in buttons:
        for button in row:
            url = button.get("url")
            if url and url not in urls:
                urls.append(url)
    body = {k: v for k, v in part.items() if k != "attachments"}
    rest = [a for a in attachments if a is not kb]
    if rest:
        body["attachments"] = rest
    text = body.get("text") or ""
    tail = "\n".join(urls)
    if tail and tail not in text:
        text = f"{text}\n\n{tail}".strip()
    if text:
        body["text"] = text[:MAX_TEXT_LIMIT]
    return body


async def _send_max_part(client, chat_id, part: dict, use_html: bool, source_mid) -> bool:
    bodies = [part]
    fallback_body = _part_without_keyboard(part)
    if fallback_body is not None:
        bodies.append(fallback_body)
    delays = PART_RETRY_DELAYS or (0,)
    last_error = None
    for attempt in range(len(delays) + 1):
        for body in bodies:
            payload_body = dict(body)
            if use_html and body.get("text"):
                payload_body["format"] = "html"
            try:
                await _send_max_tracked(client, chat_id, payload_body, "tg", source_mid)
                return True
            except Exception as error:
                last_error = error
                log.warning("MAX не принял зеркальную часть (попытка %s): %s", attempt + 1, error)
        if attempt >= len(delays):
            break
        retry_after = getattr(last_error, "retry_after", 0) or 0
        await asyncio.sleep(max(delays[attempt], retry_after))
    log.error("ПОТЕРЯ части зеркального поста TG->MAX: %s (последняя ошибка: %s)", part, last_error)
    return False


async def tg_posts_to_max(bot, messages) -> bool:
    messages = [
        m for m in messages
        if not db.published_post_by_message(
            "tg", str(getattr(m, "chat_id", None) or m.chat.id),
            str(m.message_id))
    ]
    if not messages:
        return True
    chat_id = max_channel()
    if not chat_id or not MAX_BOT_TOKEN:
        return False
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    parts, use_html = await _tg_parts(bot, client, messages)
    source_mid = str(getattr(messages[0], "message_id", "") or "")
    delivered = 0
    for part in parts:
        if await _send_max_part(client, chat_id, part, use_html, source_mid):
            delivered += 1
    if delivered == len(parts):
        for message in messages:
            ignore("tg", _tg_message_key(message), "max")
        return True
    log.error(
        "Зеркальный пост TG->MAX доставлен не целиком (%s из %s частей); TG не помечен обработанным",
        delivered, len(parts),
    )
    return False


# ---------- вложения MAX -> Telegram ----------

def max_keyboard(attachment):
    """inline_keyboard из MAX -> InlineKeyboardMarkup Telegram."""
    rows = (attachment.get("payload") or {}).get("buttons") or []
    keyboard = []
    for row in rows:
        line = []
        for button in row:
            url = button.get("url")
            text = (button.get("text") or "").strip()
            if button.get("type") != "link" or not url or not text:
                continue
            line.append(InlineKeyboardButton(text=text[:64], url=url))
        if line:
            keyboard.append(line)
    return InlineKeyboardMarkup(inline_keyboard=keyboard) if keyboard else None


async def _max_video_url(client, attachment):
    payload = attachment.get("payload") or {}
    token = payload.get("token")
    if token:
        try:
            details = await client.video_details(token)
            urls = details.get("urls") or {}
            for key in MAX_VIDEO_KEYS:
                if urls.get(key):
                    return urls[key]
        except Exception as error:
            log.debug("не получил прямые ссылки видео MAX: %s", error)
    return payload.get("url") or ""


async def _check_fetch_host(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise max_post.MaxError(f"недопустимая схема ссылки вложения: {parsed.scheme or '—'}")
    host = parsed.hostname
    if not host:
        raise max_post.MaxError("в ссылке вложения не указан хост")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise max_post.MaxError("некорректный порт в ссылке вложения") from error
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise max_post.MaxError(f"не удалось разрешить хост вложения {host}: {error}") from error
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0]))
            except ValueError:
                continue
    if not addresses:
        raise max_post.MaxError(f"не получен IP-адрес хоста вложения {host}")
    for ip in addresses:
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified or not ip.is_global):
            raise max_post.MaxError(f"запрещён внутренний адрес вложения: {ip}")


async def _fetch(url: str) -> bytes:
    """Скачать вложение потоково с лимитом 50 МБ и защитой от SSRF."""
    timeout = aiohttp.ClientTimeout(total=180)
    current = url
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for hop in range(3):
                await _check_fetch_host(current)
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location")
                        if not location:
                            raise max_post.MaxError("редирект вложения без Location")
                        if hop == 2:
                            raise max_post.MaxError("слишком много редиректов при скачивании вложения")
                        current = urljoin(current, location)
                        continue
                    if response.status != 200:
                        raise max_post.MaxError(f"не удалось скачать вложение: HTTP {response.status}",
                                                status=response.status)
                    length_header = response.headers.get("Content-Length")
                    if length_header:
                        try:
                            if int(length_header) > TG_UPLOAD_LIMIT:
                                raise max_post.MaxError("файл больше 50 МБ — Telegram не примет")
                        except ValueError:
                            pass
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        data.extend(chunk)
                        if len(data) > TG_UPLOAD_LIMIT:
                            raise max_post.MaxError("файл больше 50 МБ — Telegram не примет")
                    return bytes(data)
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        raise max_post.MaxError(f"ошибка скачивания вложения: {error}") from error
    raise max_post.MaxError("не удалось скачать вложение")


async def _max_specs(client, attachments):
    specs = []
    for attachment in attachments or []:
        kind = attachment.get("type")
        payload = attachment.get("payload") or {}
        if kind == "image":
            specs.append({"kind": "photo", "url": payload.get("url"),
                          "filename": "photo.jpg"})
        elif kind == "video":
            specs.append({"kind": "video", "url": await _max_video_url(client, attachment),
                          "filename": "video.mp4"})
        elif kind == "audio":
            specs.append({"kind": "audio", "url": payload.get("url"),
                          "filename": "audio.mp3"})
        elif kind == "file":
            specs.append({"kind": "file", "url": payload.get("url"),
                          "filename": attachment.get("filename") or "file.bin"})
        elif kind == "sticker":
            url = payload.get("url") or ""
            lower = url.lower()
            filename = "sticker.webp"
            if lower.endswith(".png"):
                filename = "sticker.png"
            elif lower.endswith(".tgs"):
                filename = "sticker.tgs"
            elif lower.endswith(".webm"):
                filename = "sticker.webm"
            specs.append({"kind": "sticker", "url": url, "filename": filename})
        elif kind == "contact":
            specs.append({"kind": "contact", "payload": payload})
        elif kind == "location":
            specs.append({"kind": "location",
                          "latitude": attachment.get("latitude"),
                          "longitude": attachment.get("longitude")})
        elif kind == "share":
            specs.append({"kind": "share", "url": payload.get("url"),
                          "title": attachment.get("title")})
        elif kind == "inline_keyboard":
            specs.append({"kind": "keyboard", "markup": max_keyboard(attachment)})
    return [spec for spec in specs if spec.get("url") or spec["kind"] in
            ("contact", "location", "keyboard")]


def _contact_number(payload):
    phone = (payload or {}).get("vcf_phone")
    if phone:
        return phone
    info = (payload or {}).get("vcf_info") or ""
    match = re.search(r"TEL[^:]*:([+\d()\-\s]+)", info)
    return match.group(1).strip() if match else ""


def _contact_name(payload):
    name = ((payload or {}).get("name") or "").strip()
    if name:
        return name
    info = (payload or {}).get("vcf_info") or ""
    match = re.search(r"FN:(.+)", info)
    return match.group(1).strip() if match else ""


def _track(item, source_mid, chat_id=None):
    """Сразу пометить сообщение бота в TG, чтобы эхо не успело вернуться в MAX."""
    if item is None:
        return item
    if chat_id is None:
        chat_id = getattr(getattr(item, "chat", None), "id", "")
    mid = getattr(item, "message_id", None)
    if mid is not None and chat_id != "":
        ignore("tg", tg_post_key(chat_id, mid), "max", source_mid)
    return item


async def _send_text(bot, chat_id, text_html, plain, markup=None, source_mid=None):
    """Текст с разметкой, разбитый по лимиту Telegram. Возвращает сообщения."""
    sent = []
    if _tg_len(plain) <= TG_TEXT_LIMIT and len(text_html) <= TG_TEXT_LIMIT * 2:
        message = await _tg_send_message(bot, chat_id, text_html, plain, markup)
        return [_track(message, source_mid, chat_id)]
    for chunk in split_chunks(plain, TG_TEXT_LIMIT):
        message = await _tg_retry(bot.send_message, chat_id, chunk, parse_mode=None)
        sent.append(_track(message, source_mid, chat_id))
    if markup and sent:
        try:
            await _tg_retry(bot.edit_message_reply_markup, chat_id, sent[-1].message_id,
                            reply_markup=markup)
        except Exception as error:
            log.warning("не удалось добавить клавиатуру к сообщению TG: %s", error)
    return sent


def _link_part_body(part: dict) -> tuple[str, str, list]:
    body = part.get("body") if isinstance(part.get("body"), dict) else part
    body = body or {}
    raw_text = body.get("text") or ""
    markup = body.get("markup") or []
    return raw_text, max_markup_to_html(raw_text, markup), body.get("attachments") or []


async def _max_message_to_tg(bot, message) -> bool:
    chat_id = tg_channel()
    if not chat_id:
        return False
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        pass

    body = message.get("body") or {}
    link = message.get("link") or {}
    text = body.get("text") or ""
    text_html = max_markup_to_html(text, body.get("markup") or [])
    attachments = list(body.get("attachments") or [])

    if link.get("type") == "forward":
        fwd_raw, fwd_html, fwd_att = _link_part_body(link.get("message") or {})
        blocks_plain = [p for p in (text.strip(), fwd_raw.strip()) if p]
        blocks_html = [p for p in (text_html, fwd_html) if p]
        text = "\n\n".join(blocks_plain)
        text_html = "\n\n".join(blocks_html)
        attachments = attachments + list(fwd_att)
    elif link.get("type") == "reply":
        reply = link.get("message") or {}
        reply_body = reply.get("body") if isinstance(reply.get("body"), dict) else reply
        rtext = ((reply_body or {}).get("text") or "").strip()
        first_line = rtext.splitlines()[0][:200] if rtext else ""
        if first_line:
            quote_plain = f"В ответ на: {first_line}"
            text = (quote_plain + "\n\n" + text).strip() if text else quote_plain
            quoted_html = html.escape(quote_plain)
            text_html = (quoted_html + "\n\n" + text_html).strip() if text_html else quoted_html

    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    specs = await _max_specs(client, attachments)

    media = [spec for spec in specs if spec["kind"] in ("photo", "video")]
    solo = [spec for spec in specs if spec["kind"] not in ("photo", "video", "share", "keyboard")]
    keyboard = next((spec["markup"] for spec in specs if spec["kind"] == "keyboard"), None)
    share_urls = [spec["url"] for spec in specs if spec["kind"] == "share" and spec.get("url")]
    if share_urls:
        tail = "\n".join(share_urls)
        text = (text + "\n\n" + tail).strip() if text else tail
        text_html = (text_html + "\n\n" + html.escape(tail)).strip() if text_html else html.escape(tail)

    orig_mid = body.get("mid")
    sent = []
    ok = True
    caption_sent = False
    caption = text_html if text and _tg_len(text) <= TG_CAPTION_LIMIT else None

    media_items = []
    total_bytes = 0
    for spec in media:
        if total_bytes >= MAX_ALBUM_DOWNLOAD_BYTES:
            log.warning("альбом MAX превысил лимит скачивания — часть медиа пропущена")
            ok = False
            break
        try:
            data = await _fetch(spec["url"])
            total_bytes += len(data)
        except Exception as error:
            log.warning("не удалось скачать %s из MAX: %s", spec["kind"], error)
            ok = False
            continue
        media_items.append((spec, data))

    try:
        if media_items:
            if len(media_items) == 1:
                spec, data = media_items[0]
                file = BufferedInputFile(data, spec["filename"])
                send_func = bot.send_photo if spec["kind"] == "photo" else bot.send_video
                try:
                    item = await _tg_send_media(send_func, chat_id, file, caption, text,
                                               markup=keyboard)
                except Exception as error:
                    log.warning("Telegram не принял %s (%s), отправляю файлом", spec["kind"], error)
                    try:
                        item = await _tg_send_media(bot.send_document, chat_id, file, caption, text)
                    except Exception as inner:
                        log.warning("Telegram не принял вложение даже файлом: %s", inner)
                        ok = False
                        item = None
                if item is not None:
                    if caption:
                        caption_sent = True
                    sent.append(_track(item, orig_mid, chat_id))
                keyboard = None
            elif keyboard:
                for index, (spec, data) in enumerate(media_items):
                    last = index == len(media_items) - 1
                    file = BufferedInputFile(data, spec["filename"])
                    item_caption = caption if index == 0 else None
                    plain_item = text if index == 0 else None
                    if item_caption:
                        caption_sent = True
                    send_func = bot.send_photo if spec["kind"] == "photo" else bot.send_video
                    try:
                        item = await _tg_send_media(
                            send_func, chat_id, file, item_caption, plain_item,
                            markup=keyboard if last else None)
                    except Exception as error:
                        log.warning("Telegram не принял медиа альбома: %s", error)
                        try:
                            item = await _tg_send_media(
                                bot.send_document, chat_id, file, item_caption, plain_item)
                        except Exception as inner:
                            log.warning("Telegram не принял файл альбома: %s", inner)
                            ok = False
                            item = None
                    if item is not None:
                        sent.append(_track(item, orig_mid, chat_id))
                keyboard = None
            else:
                for start in range(0, len(media_items), TG_MEDIA_GROUP_MAX):
                    chunk = media_items[start:start + TG_MEDIA_GROUP_MAX]
                    use_caption = bool(caption) and not caption_sent
                    group = []
                    for index, (spec, data) in enumerate(chunk):
                        item_caption = caption if (use_caption and index == 0) else None
                        file = BufferedInputFile(data, spec["filename"])
                        if spec["kind"] == "photo":
                            group.append(InputMediaPhoto(
                                media=file, caption=item_caption,
                                parse_mode="HTML" if item_caption else None))
                        else:
                            group.append(InputMediaVideo(
                                media=file, caption=item_caption,
                                parse_mode="HTML" if item_caption else None))
                    try:
                        group_sent = await _tg_retry(bot.send_media_group, chat_id, group)
                        sent.extend(_track(item, orig_mid, chat_id) for item in group_sent)
                        if use_caption:
                            caption_sent = True
                    except Exception as error:
                        log.warning("альбом MAX не принят целиком: %s", error)
                        for index, (spec, data) in enumerate(chunk):
                            file = BufferedInputFile(data, spec["filename"])
                            item_caption = caption if (use_caption and index == 0) else None
                            plain_item = text if item_caption else None
                            send_func = bot.send_photo if spec["kind"] == "photo" else bot.send_video
                            try:
                                item = await _tg_send_media(
                                    send_func, chat_id, file, item_caption, plain_item)
                            except Exception as inner:
                                log.warning("Telegram не принял медиа %s, шлю файлом: %s",
                                            spec["kind"], inner)
                                item = await _tg_send_media(
                                    bot.send_document, chat_id, file, item_caption, plain_item)
                            if item_caption:
                                caption_sent = True
                            sent.append(_track(item, orig_mid, chat_id))
                caption = None

        for spec in solo:
            if spec["kind"] == "location":
                try:
                    item = await _tg_retry(bot.send_location, chat_id, spec["latitude"],
                                           spec["longitude"])
                    sent.append(_track(item, orig_mid, chat_id))
                except Exception as error:
                    log.warning("Telegram не принял геолокацию, шлю текстом: %s", error)
                    loc_text = f"📍 Геолокация: {spec['latitude']}, {spec['longitude']}"
                    try:
                        item = await _tg_send_message(
                            bot, chat_id, html.escape(loc_text), loc_text)
                        sent.append(_track(item, orig_mid, chat_id))
                    except Exception as inner:
                        log.warning("не удалось отправить геолокацию текстом: %s", inner)
                        ok = False
                continue
            if spec["kind"] == "contact":
                phone = _contact_number(spec["payload"])
                name = _contact_name(spec["payload"]) or "Контакт"
                delivered = False
                if phone:
                    first, _, last = name.partition(" ")
                    try:
                        item = await _tg_retry(bot.send_contact, chat_id, phone, first,
                                               last or None)
                        sent.append(_track(item, orig_mid, chat_id))
                        delivered = True
                    except Exception as error:
                        log.warning("Telegram не принял контакт, шлю текстом: %s", error)
                if not delivered:
                    plain_contact = f"{name} {phone}".strip()
                    try:
                        item = await _tg_send_message(
                            bot, chat_id, html.escape(plain_contact), plain_contact)
                        sent.append(_track(item, orig_mid, chat_id))
                    except Exception as inner:
                        log.warning("не удалось отправить контакт текстом: %s", inner)
                        ok = False
                continue
            try:
                data = await _fetch(spec["url"])
            except Exception as error:
                log.warning("не удалось скачать %s из MAX: %s", spec["kind"], error)
                ok = False
                continue
            file = BufferedInputFile(data, spec["filename"])
            is_sticker = spec["kind"] == "sticker"
            item_caption = caption if (not sent and not is_sticker) else None
            try:
                if spec["kind"] == "audio":
                    try:
                        item = await _tg_send_media(bot.send_audio, chat_id, file, item_caption, text)
                    except Exception as error:
                        log.warning("Telegram не принял аудио MAX, шлю файлом: %s", error)
                        item = await _tg_send_media(bot.send_document, chat_id, file, None, None)
                        item_caption = None
                elif is_sticker:
                    try:
                        item = await _tg_retry(bot.send_sticker, chat_id, file)
                    except Exception as error:
                        log.warning("Telegram не принял стикер MAX, шлю файлом: %s", error)
                        item = await _tg_send_media(bot.send_document, chat_id, file, None, None)
                else:
                    item = await _tg_send_media(bot.send_document, chat_id, file, item_caption, text)
            except Exception as error:
                log.warning("не удалось отправить %s в Telegram: %s", spec["kind"], error)
                ok = False
                continue
            if item_caption and not is_sticker:
                caption_sent = True
            sent.append(_track(item, orig_mid, chat_id))

        if text and not caption_sent:
            try:
                sent.extend(await _send_text(bot, chat_id, text_html, text, keyboard, orig_mid))
            except Exception as error:
                log.warning("не удалось отправить текст MAX в Telegram: %s", error)
                ok = False
            keyboard = None
        elif keyboard and sent:
            try:
                await _tg_retry(bot.edit_message_reply_markup, chat_id, sent[-1].message_id,
                                reply_markup=keyboard)
            except Exception as error:
                log.warning("не удалось поставить клавиатуру на пост в TG: %s", error)
    except Exception:
        log.exception("непредвиденная ошибка пересылки поста MAX в Telegram")
        ok = False

    if ok and orig_mid:
        ignore("max", orig_mid, "tg")
    return ok


async def max_message_to_tg(bot, message) -> bool:
    """Обёртка: пока идёт отправка в TG, входящие channel_post ждут снятия счётчика."""
    global _tg_sending
    _tg_sending += 1
    try:
        return await _max_message_to_tg(bot, message)
    finally:
        _tg_sending -= 1


# ---------- Telegram -> MAX ----------

async def _flush_album(bot, key):
    try:
        await asyncio.sleep(ALBUM_DEBOUNCE)
        messages = list(_albums.get(key, []))
        messages.sort(key=lambda item: getattr(item, "message_id", 0))
        if messages:
            await tg_posts_to_max(bot, messages)
        _albums.pop(key, None)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("не удалось переслать альбом Telegram в MAX")
    finally:
        if _album_tasks.get(key) is asyncio.current_task():
            _album_tasks.pop(key, None)


def _is_tg_channel(chat) -> bool:
    configured = str(tg_channel())
    if str(chat.id) == configured:
        return True
    username = (getattr(chat, "username", "") or "").lower()
    return bool(username) and username == configured.lstrip("@").lower()


async def on_tg_post(bot, message) -> None:
    if not enabled() or not _is_tg_channel(message.chat):
        return
    chat_id = message.chat.id
    if db.published_post_by_message("tg", str(chat_id), str(message.message_id)):
        return  # пост расписания публикует и обновляет ядро напрямую
    author_id = getattr(getattr(message, "from_user", None), "id", None)
    if author_id and author_id == getattr(bot, "id", None):
        return
    if _tg_sending:
        deadline = asyncio.get_running_loop().time() + 5
        while _tg_sending and asyncio.get_running_loop().time() < deadline:
            if seen("tg", _tg_message_key(message)):
                return
            await asyncio.sleep(0.05)
    if seen("tg", _tg_message_key(message)):
        return
    if message.media_group_id:
        key = (chat_id, message.media_group_id)
        bucket = _albums.setdefault(key, [])
        if all(getattr(m, "message_id", None) != message.message_id for m in bucket):
            bucket.append(message)
        old_task = _album_tasks.get(key)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        _album_tasks[key] = _spawn(_flush_album(bot, key))
        return
    await tg_posts_to_max(bot, [message])


# ---------- MAX -> обработка обновлений ----------

def _bot_added_info(update: dict) -> dict:
    chat = update.get("chat") if isinstance(update.get("chat"), dict) else {}
    info = {
        "chat_id": update.get("chat_id") if update.get("chat_id") is not None else chat.get("chat_id"),
        "title": update.get("title") or chat.get("title") or "",
    }
    if "is_channel" in update:
        info["is_channel"] = update.get("is_channel")
    return info


def _trusted_bot_added(update: dict) -> bool:
    """bot_added для /maxchannel: бота добавил в канал суперadmin из ADMINS."""
    chat = update.get("chat") if isinstance(update.get("chat"), dict) else {}
    is_channel = update.get("is_channel")
    if is_channel is None:
        is_channel = chat.get("is_channel")
    if is_channel is not True:
        return False
    user = update.get("user") if isinstance(update.get("user"), dict) else {}
    uid = user.get("user_id")
    if uid is None:
        uid = user.get("id")
    if uid is None:
        uid = update.get("user_id")
    if uid is None or isinstance(uid, bool):
        return False
    try:
        uid_int = int(uid)
    except (TypeError, ValueError):
        return False
    for admin in config.ADMINS:
        try:
            if int(admin) == uid_int:
                return True
        except (TypeError, ValueError):
            continue
    return False


async def _handle_max_callback(update: dict, client=None) -> None:
    callback = update.get("callback") or {}
    callback_id = str(callback.get("callback_id") or "")
    payload = str(callback.get("payload") or "")
    if not payload.startswith(("pub:join:", "pub:clean:")):
        return
    if callback_id and db.mirror_known("max_cb", callback_id):
        return
    if client is None:
        client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    try:
        schedule_id = int(payload.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        if callback_id:
            db.mirror_add("max_cb", callback_id, "callback")
            try:
                await client.answer_callback(callback_id, "Некорректная кнопка")
            except Exception as error:
                log.warning("MAX: не удалось ответить на некорректную кнопку: %s", error)
        return

    user = callback.get("user") if isinstance(callback.get("user"), dict) else {}
    max_user_id = str(user.get("user_id")) if user.get("user_id") is not None else None
    username = str(user.get("username") or "")
    full_name = " ".join(str(user[k]) for k in ("first_name", "last_name") if user.get(k)).strip()
    if not full_name:
        full_name = username
    message = update.get("message") or {}
    mid = (message.get("body") or {}).get("mid")
    chat_id = (message.get("recipient") or {}).get("chat_id")

    action = "join" if payload.startswith("pub:join:") else "clean"
    try:
        reply_text, plan = await assignments.prepare_schedule_callback(
            action, schedule_id, platform="max", username=username, full_name=full_name,
            chat_id=str(chat_id) if chat_id is not None else "",
            message_id=str(mid) if mid is not None else "",
            max_user_id=max_user_id,
        )
    except Exception:
        log.exception("MAX callback: ошибка обработки кнопки %s", payload)
        raise
    # Запись дедупликации синхронна и идёт сразу за коммитом SQLite без промежуточного
    # await: таймаут вебхука 25 с не может отменить задачу между ними.
    if callback_id:
        db.mirror_add("max_cb", callback_id, "callback")
    try:
        await client.answer_callback(callback_id, str(reply_text or ""))
    except Exception as error:
        log.warning("MAX: не удалось отправить ответ на callback %s: %s", callback_id, error)
    try:
        await assignments.run_volunteer_plan(plan)
    except Exception as error:
        log.warning("MAX callback: ошибка фоновой синхронизации для %s: %s", payload, error)


async def _ensure_max_bot_id(client=None, force: bool = False) -> None:
    global _max_bot_id, _max_bot_id_attempt
    if _max_bot_id and not force:
        return
    now = time.monotonic()
    if not force and _max_bot_id_attempt and now - _max_bot_id_attempt < MAX_BOT_ID_RETRY_SEC:
        return
    _max_bot_id_attempt = now
    if client is None:
        client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    try:
        me = await client.get_me()
    except Exception as error:
        log.warning("MAX: не удалось получить user_id бота через /me: %s", error)
        return
    uid = me.get("user_id") if isinstance(me, dict) else None
    if uid is None and isinstance(me, dict):
        uid = me.get("id")
    if uid is not None:
        _max_bot_id = str(uid)


async def handle_max_update(bot, update, client=None) -> None:
    _maybe_cleanup()
    update_type = update.get("update_type")
    if update_type == "bot_added":
        if not _trusted_bot_added(update):
            log.warning("MAX: bot_added отклонён для поиска канала (нужен канал и суперadmin из ADMINS)")
            return
        info = _bot_added_info(update)
        for fut in list(_channel_waiters):
            if not fut.done():
                fut.set_result(info)
        return
    if update_type == "message_callback":
        await _handle_max_callback(update, client=client)
        return
    if not enabled() or update_type != "message_created":
        return
    message = update.get("message") or {}
    recipient = message.get("recipient") or {}
    if recipient.get("chat_type") != "channel":
        return
    if str(recipient.get("chat_id")) != str(max_channel()):
        return
    since = int(db.get_app_setting("max_mirror_since") or 0)
    if since and int(message.get("timestamp") or 0) < since:
        return
    mid = (message.get("body") or {}).get("mid")
    if not mid or seen("max", mid) or db.mirror_known("max_in", mid):
        return
    sender = message.get("sender") or {}
    sender_id = sender.get("user_id") or sender.get("id")
    if sender_id is not None and _max_bot_id is None:
        await _ensure_max_bot_id(client)
    if _max_bot_id and sender_id is not None and str(sender_id) == str(_max_bot_id):
        ignore("max", mid)
        return

    chat_key = str(recipient.get("chat_id"))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    while _inflight.get(chat_key, 0) > 0 and loop.time() < deadline:
        if seen("max", mid):
            return
        await asyncio.sleep(0.05)
    if seen("max", mid):
        return
    ok = await max_message_to_tg(bot, message)
    if ok and mid:
        db.mirror_add("max_in", mid, "tg")


# ---------- вебхук MAX ----------

def webhook_url() -> str:
    return MAX_WEBHOOK_URL


def webhook_problem() -> str:
    """Почему URL не годится для MAX, или пустая строка."""
    if not MAX_WEBHOOK_URL:
        return ""
    parsed = urlparse(MAX_WEBHOOK_URL)
    if parsed.scheme != "https":
        return "нужен https://"
    if not parsed.hostname:
        return "не указан хост"
    try:
        port = parsed.port
    except ValueError:
        return "некорректный порт"
    if port is not None:
        return "порт в URL писать нельзя: MAX ждёт 443"
    if parsed.path.rstrip("/") != WEBHOOK_PATH:
        return f"путь должен быть {WEBHOOK_PATH}"
    if not MAX_WEBHOOK_SECRET:
        return "Задай MAX_WEBHOOK_SECRET в .env — без секрета вебхук небезопасен"
    if not config.MAX_WEBHOOK_SECRET_RE.fullmatch(MAX_WEBHOOK_SECRET):
        return "MAX_WEBHOOK_SECRET должен содержать 5–256 символов [A-Za-z0-9_-]"
    return ""


def webhook_mode() -> bool:
    """Вебхук включается только при корректном URL, секрете и токене MAX."""
    return bool(MAX_BOT_TOKEN and webhook_url() and not webhook_problem())


def webhook_running() -> bool:
    """Вебхук-сервер реально поднят в этом процессе."""
    return _webhook_running


def _extract_updates(payload):
    """MAX присылает один Update; принимаем и обёртку списком на всякий случай."""
    if isinstance(payload, dict):
        if "update_type" in payload:
            return [payload]
        updates = payload.get("updates")
        if isinstance(updates, list):
            return [item for item in updates if isinstance(item, dict)]
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


async def _process_webhook_update(bot, update: dict) -> None:
    if update.get("update_type") == "message_created":
        message = update.get("message") or {}
        mid = (message.get("body") or {}).get("mid")
        if mid and db.mirror_known("max_in", mid):
            return
    await handle_max_update(bot, update)


def make_webhook_app(bot=None, secret=None) -> web.Application:
    """HTTP-приёмник вебхука: 200 только после синхронной обработки, иначе 500."""
    expected = MAX_WEBHOOK_SECRET if secret is None else secret
    if not expected:
        raise ValueError("MAX_WEBHOOK_SECRET не задан — вебхук без секрета запрещён")

    async def handle(request):
        given = request.headers.get("X-Max-Bot-Api-Secret", "") or ""
        try:
            valid = hmac.compare_digest(
                given.encode("utf-8"), expected.encode("utf-8"))
        except Exception:
            valid = False
        if not valid:
            return web.Response(status=403)
        try:
            payload = await request.json()
        except Exception as error:
            log.warning("MAX webhook: не разобрал JSON: %s", error)
            return web.Response(status=400)
        updates = _extract_updates(payload)
        if not updates:
            log.warning("MAX webhook: неизвестный payload без update_type")
            return web.json_response({"success": True})
        try:
            for update in updates:
                await asyncio.wait_for(_process_webhook_update(bot, update), timeout=25)
        except Exception:
            log.exception("MAX webhook: ошибка синхронной обработки обновления")
            return web.json_response({"success": False}, status=500)
        return web.json_response({"success": True})

    async def on_cleanup(_app):
        global _webhook_running
        _webhook_running = False

    app = web.Application()
    app.on_cleanup.append(on_cleanup)
    for path in {WEBHOOK_PATH, "/max/webhook"}:
        app.router.add_post(path, handle)
        app.router.add_post(path + "/", handle)
    return app


async def _webhook_worker(bot, queue):
    """Совместимость со старым вызовом; start_webhook очередь больше не использует."""
    while True:
        update = await queue.get()
        try:
            await handle_max_update(bot, update)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ошибка зеркалирования поста MAX (webhook)")
        finally:
            queue.task_done()


async def start_webhook(bot):
    """Поднять приёмник и оформить подписку. Возвращает (runner, None)."""
    global _webhook_running
    runner = web.AppRunner(make_webhook_app(bot, secret=MAX_WEBHOOK_SECRET))
    try:
        await runner.setup()
        site = web.TCPSite(runner, MAX_WEBHOOK_HOST, MAX_WEBHOOK_PORT)
        await site.start()
    except Exception:
        await runner.cleanup()
        raise
    _webhook_running = True
    log.info(
        "MAX: вебхук слушает %s:%s%s -> %s",
        MAX_WEBHOOK_HOST, MAX_WEBHOOK_PORT, WEBHOOK_PATH, webhook_url(),
    )
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    _spawn(_ensure_max_bot_id(client, force=True))
    _spawn(_ensure_subscription(client))
    return runner, None


async def _ensure_subscription(client):
    """Оформить подписку; при сетевой ошибке повторять с растущей паузой."""
    delay = 60
    while True:
        try:
            current = await client.subscriptions()
        except Exception as error:
            log.warning("MAX: не получил список вебхуков (%s), подписываюсь", error)
            current = None
        # Сначала подписка, потом удаление чужих адресов: если POST не пройдёт,
        # прежняя рабочая подписка останется на месте.
        try:
            await client.subscribe(webhook_url(), MAX_WEBHOOK_SECRET,
                                   WEBHOOK_UPDATE_TYPES)
            log.info("MAX: подписка на вебхук оформлена")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning(
                "MAX: подписка на %s не оформилась (%s); повтор через %s с. "
                "Проверь HTTPS/443, сертификат и MAX_API_URL",
                webhook_url(), error, delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 1800)
            continue
        if current is None:
            try:
                current = await client.subscriptions()
            except Exception as error:
                log.warning("MAX: не удалось перечитать список вебхуков: %s", error)
                current = []
        for subscription in current:
            url = subscription.get("url") if isinstance(subscription, dict) else ""
            if not url or url == webhook_url():
                continue
            try:
                await client.unsubscribe(url)
                log.info("MAX: старый вебхук %s снят", url)
            except Exception as error:
                log.warning("MAX: не удалось снять вебхук %s: %s", url, error)
        return


async def _drain_poll_pages(client, marker) -> Optional[str]:
    """Дочитать накопленный хвост до конца, сохраняя marker после страниц."""
    drain_marker = marker
    for _page in range(1000):
        updates, next_marker = await client.updates(
            drain_marker, timeout=0, types=WEBHOOK_UPDATE_TYPES)
        advanced = next_marker is not None and str(next_marker) != str(drain_marker or "")
        if next_marker is not None:
            drain_marker = str(next_marker)
            db.set_app_setting("max_poll_marker", drain_marker)
        if not updates or next_marker is None or not advanced:
            return drain_marker
    log.warning("MAX: drain достиг предела 1000 страниц — продолжаю опрос с текущего marker")
    return drain_marker


async def _handle_poll_update(bot, update: dict) -> bool:
    delays = UPDATE_RETRY_DELAYS
    for attempt in range(len(delays) + 1):
        try:
            await handle_max_update(bot, update)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if attempt >= len(delays):
                log.exception("ошибка зеркалирования поста MAX после %s попыток", attempt + 1)
                return False
            log.warning("MAX update не обработан (%s), повтор через %s с", error, delays[attempt])
            await asyncio.sleep(delays[attempt])
    return False


async def poll_max(bot) -> None:
    """Long polling обновлений MAX. Подтверждённый marker хранится в app_settings."""
    global _poll_running, _poll_task
    if not MAX_BOT_TOKEN:
        return
    _poll_running = True
    _poll_task = asyncio.current_task()
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    await _ensure_max_bot_id(client, force=True)
    try:
        # Пока подписка на вебхук жива, MAX не отдаёт обновления long polling-ом.
        unsub_delay = 60
        while True:
            try:
                subscriptions = await client.subscriptions()
                urls = [str(s.get("url")) for s in subscriptions
                        if isinstance(s, dict) and s.get("url")]
                if not urls:
                    break
                for url in urls:
                    await client.unsubscribe(url)
                    log.info("MAX: вебхук %s снят для перехода на long polling", url)
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning(
                    "MAX: не удалось снять вебхук для long polling (%s); повтор через %s с",
                    error, unsub_delay,
                )
                await asyncio.sleep(unsub_delay)
                unsub_delay = min(unsub_delay * 2, 600)

        marker = db.get_app_setting("max_poll_marker") or None
        error_delay = 2.0
        while True:
            try:
                _maybe_cleanup()
                if not enabled() or not max_channel():
                    await asyncio.sleep(10)
                    marker = db.get_app_setting("max_poll_marker") or None
                    continue
                saved_marker = db.get_app_setting("max_poll_marker") or None
                if saved_marker != marker:
                    marker = saved_marker
                if not marker:
                    if not db.get_app_setting("max_mirror_since"):
                        db.set_app_setting("max_mirror_since", int(time.time() * 1000))
                    marker = await _drain_poll_pages(client, None)
                    error_delay = 2.0
                    continue

                updates, next_marker = await client.updates(
                    marker, timeout=30, types=WEBHOOK_UPDATE_TYPES)
                error_delay = 2.0
                batch_ok = True
                for update in updates:
                    if not await _handle_poll_update(bot, update):
                        batch_ok = False
                        break
                if next_marker is not None and batch_ok:
                    marker = str(next_marker)
                    db.set_app_setting("max_poll_marker", marker)
                else:
                    # При сбое пачки marker не двигаем: повторно вычитаем с подтверждённого
                    # места, уже доставленные посты отсекаются по mirror_map / max_in.
                    await asyncio.sleep(2 if batch_ok else 0.5)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                status = getattr(error, "status", 0) or 0
                retry_after = getattr(error, "retry_after", 0) or 0
                if status == 429:
                    wait = max(error_delay, retry_after, 1.0)
                else:
                    wait = error_delay
                log.warning("опрос MAX не удался (%s, HTTP %s); пауза %s с", error, status, wait)
                await asyncio.sleep(wait)
                error_delay = min(max(error_delay * 2, 4.0), 300.0)
    except asyncio.CancelledError:
        raise
    finally:
        _poll_running = False
        if _poll_task is asyncio.current_task():
            _poll_task = None


async def find_max_channel(timeout: float = 60.0) -> Optional[dict]:
    """Найти канал по событию bot_added, не конфликтуя с poll_max."""
    loop = asyncio.get_running_loop()
    if _poll_running:
        fut = loop.create_future()
        _channel_waiters.append(fut)
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            if fut in _channel_waiters:
                _channel_waiters.remove(fut)

    if not MAX_BOT_TOKEN:
        return None
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    deadline = loop.time() + timeout
    marker = None
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        req_timeout = int(max(1, min(5, remaining)))
        try:
            updates, next_marker = await asyncio.wait_for(
                client.updates(marker, timeout=req_timeout, types="bot_added"),
                timeout=max(1.0, remaining),
            )
        except asyncio.TimeoutError:
            return None
        except max_post.MaxError as error:
            if error.status in (401, 403):
                raise
            log.warning("find_max_channel: ошибка /updates (%s)", error)
            await asyncio.sleep(min(2.0, max(0.0, deadline - loop.time())))
            continue
        if next_marker is not None:
            marker = next_marker
        for update in updates:
            if update.get("update_type") == "bot_added" and _trusted_bot_added(update):
                return _bot_added_info(update)
