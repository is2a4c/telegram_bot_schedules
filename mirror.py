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
import logging
import re
import time
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
)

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
MAX_TEXT_LIMIT = 4000

MAX_VIDEO_KEYS = ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240")

# Свежие id, созданные ботом: память закрывает окно, пока запись ещё не легла
# в SQLite или пока апдейт о собственном посте уже летит обратно.
_recent = set()

_albums = {}
_album_tasks = {}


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
    transport = "вебхук" if webhook_mode() else "long polling"
    return (
        f"<b>Зеркало каналов: {state}</b>\n"
        f"Telegram: <code>{html.escape(tg_channel() or 'не настроен')}</code>\n"
        f"MAX: <code>{html.escape(max_channel() or 'не настроен')}</code>\n"
        f"Приём обновлений MAX: {transport}"
    )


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
            return ""  # обёртку убираем, содержимое остаётся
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
        # MAX прислал смещения в кодовых точках
        return start, end
    return _utf16_index(text, start), len(text)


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

    # Пересекающиеся интервалы нельзя выразить вложенными HTML-тегами:
    # лучше отдать текст без разметки, чем невалидный HTML.
    stack = []
    for start, end, _open, _close in sorted(spans, key=lambda x: (x[0], -x[1])):
        while stack and stack[-1] <= start:
            stack.pop()
        if stack and end > stack[-1]:
            return html.escape(text, quote=False)
        stack.append(end)

    positions = sorted({0, len(text)} | {s for s, _, _, _ in spans} | {e for _, e, _, _ in spans})
    starts, ends = {}, {}
    for start, end, open_tag, close_tag in spans:
        starts.setdefault(start, []).append((end, open_tag, close_tag))
        ends.setdefault(end, []).append((start, open_tag, close_tag))

    parts, stack = [], []
    for index, position in enumerate(positions[:-1]):
        for start, _open, close_tag in sorted(ends.get(position, []), key=lambda x: -x[0]):
            if any(item[0] == start and item[2] == close_tag for item in stack):
                parts.append(close_tag)
                stack[:] = [item for item in stack if not (item[0] == start and item[2] == close_tag)]
        for _end, open_tag, close_tag in sorted(starts.get(position, []), key=lambda x: -x[0]):
            parts.append(open_tag)
            stack.append((position, open_tag, close_tag))
        parts.append(html.escape(text[position:positions[index + 1]], quote=False))
    parts.extend(item[2] for item in reversed(stack))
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
    """inline-кнопки-ссылки Telegram -> MAX inline_keyboard."""
    markup = getattr(message, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) if markup else None
    if not rows:
        return None
    buttons = []
    for row in rows:
        line = []
        for button in row:
            url = getattr(button, "url", None)
            text = (getattr(button, "text", "") or "").strip()
            if not url or not text or url.lower().startswith("tg://"):
                continue
            line.append({"type": "link", "text": text[:128], "url": url[:2048]})
        if line:
            buttons.append(line)
    if not buttons:
        return None
    return {"type": "inline_keyboard", "payload": {"buttons": buttons}}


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

    # Загружаем group-медиа (фото/видео) в одно сообщение.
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


async def tg_posts_to_max(bot, messages):
    chat_id = max_channel()
    if not chat_id or not MAX_BOT_TOKEN:
        return
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    parts, use_html = await _tg_parts(bot, client, messages)
    for part in parts:
        body = dict(part)
        if use_html:
            body["format"] = "html"
        try:
            payload = await client.send(chat_id, body)
        except Exception as error:
            log.warning("MAX не принял зеркальный пост: %s", error)
            continue
        ignore("max", max_post.message_id(payload), "tg",
               getattr(messages[0], "message_id", ""))
    for message in messages:
        # Даже частично пересланный пост не повторяем целиком.
        ignore("tg", getattr(message, "message_id", ""), "max")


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


async def _fetch(url: str) -> bytes:
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            data = await response.read()
    if len(data) > TG_UPLOAD_LIMIT:
        raise RuntimeError("файл больше 50 МБ — Telegram не примет")
    return data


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


def _track(item, source_mid):
    """Сразу пометить сообщение бота в TG, чтобы эхо не успело вернуться в MAX."""
    ignore("tg", getattr(item, "message_id", ""), "max", source_mid)
    return item


async def _send_text(bot, chat_id, text_html, plain, markup=None, source_mid=None):
    """Текст с разметкой, разбитый по лимиту Telegram. Возвращает сообщения."""
    sent = []
    if _tg_len(plain) <= TG_TEXT_LIMIT and len(text_html) <= TG_TEXT_LIMIT * 2:
        message = await bot.send_message(chat_id, text_html, parse_mode="HTML",
                                         reply_markup=markup)
        return [_track(message, source_mid)]
    for chunk in split_chunks(plain, TG_TEXT_LIMIT):
        message = await bot.send_message(chat_id, html.escape(chunk), parse_mode="HTML")
        sent.append(_track(message, source_mid))
    if markup and sent:
        try:
            await bot.edit_message_reply_markup(chat_id, sent[-1].message_id,
                                                reply_markup=markup)
        except Exception:
            pass
    return sent


_tg_sending = 0


async def max_message_to_tg(bot, message):
    """Обёртка: пока идёт отправка в TG, входящие channel_post немного ждут."""
    global _tg_sending
    _tg_sending += 1
    try:
        await _max_message_to_tg(bot, message)
    finally:
        _tg_sending -= 1


async def _max_message_to_tg(bot, message):
    chat_id = tg_channel()
    if not chat_id:
        return
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        pass

    body = message.get("body") or {}
    link = message.get("link") or {}
    if link.get("type") == "forward":
        forwarded = link.get("message") or {}
        if forwarded and not (body.get("text") or body.get("attachments")):
            body = forwarded
    text = body.get("text") or ""
    markup = body.get("markup") or []
    text_html = max_markup_to_html(text, markup)
    attachments = body.get("attachments") or []

    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    specs = await _max_specs(client, attachments)

    media = [spec for spec in specs if spec["kind"] in ("photo", "video")]
    solo = [spec for spec in specs if spec["kind"] not in ("photo", "video", "share", "keyboard")]
    keyboard = next((spec["markup"] for spec in specs if spec["kind"] == "keyboard"), None)
    share_urls = [spec["url"] for spec in specs if spec["kind"] == "share" and spec.get("url")]
    if share_urls:
        tail = "\n".join(share_urls)
        text = (text + "\n\n" + tail).strip() if text else tail
        text_html = max_markup_to_html(text, markup)

    orig_mid = (message.get("body") or {}).get("mid")
    sent = []
    caption_sent = False
    caption = text_html if bool(text) and _tg_len(text) <= TG_CAPTION_LIMIT else None

    # Скачиваем медиа; недоступное вложение пропускаем, остальное пересылаем.
    media_items = []
    for spec in media:
        try:
            data = await _fetch(spec["url"])
        except Exception as error:
            log.warning("не удалось скачать %s из MAX: %s", spec["kind"], error)
            continue
        media_items.append((spec, data))

    if media_items:
        if len(media_items) == 1:
            spec, data = media_items[0]
            file = BufferedInputFile(data, spec["filename"])
            caption_sent = bool(caption)
            kwargs = {"caption": caption,
                      "parse_mode": "HTML" if caption else None,
                      "reply_markup": keyboard}
            try:
                if spec["kind"] == "photo":
                    item = await bot.send_photo(chat_id, file, **kwargs)
                else:
                    item = await bot.send_video(chat_id, file, **kwargs)
            except Exception as error:
                # Формат не приняли — отдаём исходник файлом, не теряя пост.
                log.warning("Telegram не принял %s: %s", spec["kind"], error)
                file = BufferedInputFile(data, spec["filename"])
                item = await bot.send_document(chat_id, file, **kwargs)
            sent.append(_track(item, orig_mid))
            keyboard = None
        elif keyboard:
            # sendMediaGroup не принимает клавиатуру — отправляем по одному.
            for index, (spec, data) in enumerate(media_items):
                last = index == len(media_items) - 1
                file = BufferedInputFile(data, spec["filename"])
                item_caption = caption if index == 0 else None
                caption_sent = caption_sent or bool(item_caption)
                if spec["kind"] == "photo":
                    sent.append(_track(await bot.send_photo(
                        chat_id, file, caption=item_caption,
                        parse_mode="HTML" if item_caption else None,
                        reply_markup=keyboard if last else None), orig_mid))
                else:
                    sent.append(_track(await bot.send_video(
                        chat_id, file, caption=item_caption,
                        parse_mode="HTML" if item_caption else None,
                        reply_markup=keyboard if last else None), orig_mid))
            keyboard = None
        else:
            for start in range(0, len(media_items), TG_MEDIA_GROUP_MAX):
                chunk = media_items[start:start + TG_MEDIA_GROUP_MAX]
                group = []
                for spec, data in chunk:
                    item_caption = caption if not sent and not group else None
                    caption_sent = caption_sent or bool(item_caption)
                    file = BufferedInputFile(data, spec["filename"])
                    if spec["kind"] == "photo":
                        group.append(InputMediaPhoto(
                            media=file, caption=item_caption,
                            parse_mode="HTML" if item_caption else None))
                    else:
                        group.append(InputMediaVideo(
                            media=file, caption=item_caption,
                            parse_mode="HTML" if item_caption else None))
                if len(group) == 1:
                    spec, data = chunk[0]
                    file = BufferedInputFile(data, spec["filename"])
                    item = (await bot.send_photo(chat_id, file)
                            if spec["kind"] == "photo"
                            else await bot.send_video(chat_id, file))
                    sent.append(_track(item, orig_mid))
                    continue
                try:
                    sent.extend(_track(item, orig_mid)
                                for item in await bot.send_media_group(chat_id, group))
                except Exception as error:
                    # Одно битое вложение не должно уносить весь альбом.
                    log.warning("альбом MAX не принят целиком: %s", error)
                    for index, (spec, data) in enumerate(chunk):
                        file = BufferedInputFile(data, spec["filename"])
                        item_caption = caption if not sent and index == 0 else None
                        caption_sent = caption_sent or bool(item_caption)
                        kwargs = {"caption": item_caption,
                                  "parse_mode": "HTML" if item_caption else None}
                        if spec["kind"] == "photo":
                            item = await bot.send_photo(chat_id, file, **kwargs)
                        else:
                            item = await bot.send_video(chat_id, file, **kwargs)
                        sent.append(_track(item, orig_mid))
            caption = None

    for spec in solo:
        if spec["kind"] == "location":
            item = await bot.send_location(chat_id, spec["latitude"], spec["longitude"])
            sent.append(_track(item, orig_mid))
            continue
        if spec["kind"] == "contact":
            phone = _contact_number(spec["payload"])
            name = _contact_name(spec["payload"]) or "Контакт"
            if phone:
                first, _, last = name.partition(" ")
                item = await bot.send_contact(chat_id, phone, first, last or None)
                sent.append(_track(item, orig_mid))
            elif name != "Контакт":
                item = await bot.send_message(chat_id, html.escape(name))
                sent.append(_track(item, orig_mid))
            continue
        try:
            data = await _fetch(spec["url"])
        except Exception as error:
            log.warning("не удалось скачать %s из MAX: %s", spec["kind"], error)
            continue
        file = BufferedInputFile(data, spec["filename"])
        item_caption = caption if not sent else None
        caption_sent = caption_sent or bool(item_caption)
        kwargs = {"caption": item_caption,
                  "parse_mode": "HTML" if item_caption else None}
        if spec["kind"] == "audio":
            try:
                item = await bot.send_audio(chat_id, file, **kwargs)
            except Exception:
                file = BufferedInputFile(data, spec["filename"])
                item = await bot.send_document(chat_id, file, **kwargs)
        elif spec["kind"] == "sticker":
            try:
                item = await bot.send_sticker(chat_id, file)
            except Exception:
                file = BufferedInputFile(data, spec["filename"])
                item = await bot.send_document(chat_id, file, **kwargs)
        else:
            item = await bot.send_document(chat_id, file, **kwargs)
        sent.append(_track(item, orig_mid))

    if text and not caption_sent:
        sent.extend(await _send_text(bot, chat_id, text_html, text, keyboard,
                                     orig_mid))
        keyboard = None
    elif keyboard and sent:
        try:
            await bot.edit_message_reply_markup(chat_id, sent[-1].message_id,
                                                reply_markup=keyboard)
        except Exception:
            pass

    # Источник тоже помечаем: повторный апдейт не даст второй копии.
    ignore("max", orig_mid, "tg")


# ---------- Telegram -> MAX ----------

async def _flush_album(bot, key):
    await asyncio.sleep(1.0)
    messages = _albums.pop(key, [])
    _album_tasks.pop(key, None)
    messages.sort(key=lambda item: item.message_id)
    if messages:
        await tg_posts_to_max(bot, messages)


def _is_tg_channel(chat) -> bool:
    configured = str(tg_channel())
    if str(chat.id) == configured:
        return True
    username = (getattr(chat, "username", "") or "").lower()
    return bool(username) and username == configured.lstrip("@").lower()


async def on_tg_post(bot, message):
    if not enabled():
        return
    if not _is_tg_channel(message.chat):
        return
    author_id = getattr(getattr(message, "from_user", None), "id", None)
    if author_id and author_id == getattr(bot, "id", None):
        return  # собственный пост бота, независимо от mirror_map
    if _tg_sending:
        # Свой пост ещё отправляется; дать mirror_map записать его id.
        await asyncio.sleep(0.2)
    if seen("tg", message.message_id):
        return
    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        _albums.setdefault(key, []).append(message)
        if key not in _album_tasks:
            _album_tasks[key] = asyncio.create_task(_flush_album(bot, key))
        return
    await tg_posts_to_max(bot, [message])


# ---------- MAX -> Telegram ----------

async def handle_max_update(bot, update):
    if not enabled():
        return
    if update.get("update_type") != "message_created":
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
    if not mid or seen("max", mid):
        return
    # Дать нашему собственному send() время записать mid в mirror_map.
    await asyncio.sleep(0.3)
    if seen("max", mid):
        return
    await max_message_to_tg(bot, message)


# ---------- вебхук MAX ----------

WEBHOOK_PATH = MAX_WEBHOOK_PATH
WEBHOOK_UPDATE_TYPES = ["message_created"]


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
    return ""


def webhook_mode() -> bool:
    """Вебхук включается, когда задан корректный публичный URL и есть токен MAX."""
    return bool(MAX_BOT_TOKEN and MAX_WEBHOOK_URL and not webhook_problem())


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


def make_webhook_app(queue, secret=None):
    """HTTP-приёмник вебхука. Отвечает 200 сразу, обработка идёт в очереди."""
    expected = MAX_WEBHOOK_SECRET if secret is None else secret

    async def handle(request):
        if expected:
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
        if queue.maxsize and queue.qsize() + len(updates) > queue.maxsize:
            return web.Response(status=503)  # MAX повторит доставку
        for update in updates:
            queue.put_nowait(update)
        return web.Response(status=200)

    app = web.Application()
    # Принимаем и настроенный путь, и исторический /max/webhook: прокси мог
    # сохранить путь как есть или переписать его.
    for path in {WEBHOOK_PATH, "/max/webhook"}:
        app.router.add_post(path, handle)
        app.router.add_post(path + "/", handle)
    return app


async def _webhook_worker(bot, queue):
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
    """Поднять приёмник и оформить подписку. Возвращает (runner, worker)."""
    queue = asyncio.Queue(maxsize=1000)
    worker = asyncio.create_task(_webhook_worker(bot, queue))
    runner = web.AppRunner(make_webhook_app(queue))
    try:
        await runner.setup()
        site = web.TCPSite(runner, MAX_WEBHOOK_HOST, MAX_WEBHOOK_PORT)
        await site.start()
    except Exception:
        worker.cancel()
        await runner.cleanup()
        raise
    log.info(
        "MAX: вебхук слушает %s:%s%s -> %s",
        MAX_WEBHOOK_HOST, MAX_WEBHOOK_PORT, WEBHOOK_PATH, webhook_url(),
    )
    if not MAX_WEBHOOK_SECRET:
        log.warning("MAX_WEBHOOK_SECRET не задан — вебхук принимает любой запрос")

    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    asyncio.create_task(_ensure_subscription(client))
    return runner, worker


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
            except Exception:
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


async def poll_max(bot):
    """Long polling обновлений MAX. Marker хранится в app_settings."""
    if not MAX_BOT_TOKEN:
        return
    client = max_post.MaxClient(MAX_BOT_TOKEN, MAX_API_URL, MAX_CA_FILE)
    # Пока подписка на вебхук жива, MAX не отдаёт обновления long polling-ом.
    delay = 60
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
                "MAX: не удалось снять вебхук для long polling (%s); "
                "повтор через %s с", error, delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 600)
    drain_misses = 0
    while True:
        try:
            if not enabled() or not max_channel():
                await asyncio.sleep(10)
                continue
            marker = db.get_app_setting("max_update_marker")
            if not marker:
                # Первый запуск: пропустить накопленное, не заливая канал.
                # Страниц может быть много (limit=100 на запрос), поэтому
                # вычитываем marker до конца, а не только первую страницу.
                if not db.get_app_setting("max_mirror_since"):
                    db.set_app_setting("max_mirror_since", int(time.time() * 1000))
                drain_marker = None
                for _ in range(50):
                    updates, next_marker = await client.updates(
                        drain_marker, timeout=0, types="message_created")
                    if next_marker:
                        drain_marker = next_marker
                    if not updates or not next_marker:
                        break
                if drain_marker:
                    db.set_app_setting("max_update_marker", drain_marker)
                    drain_misses = 0
                    continue
                drain_misses += 1
                if drain_misses < 3:
                    continue
                # MAX не дал точку отсчёта — работаем без marker, дедуп по mid.
                log.warning("MAX не вернул marker, опрашиваю без него")
                marker = None
            updates, next_marker = await client.updates(
                int(marker) if marker else None,
                timeout=30, types="message_created")
            for update in updates:
                try:
                    await handle_max_update(bot, update)
                except Exception:
                    log.exception("ошибка зеркалирования поста MAX")
            if next_marker:
                db.set_app_setting("max_update_marker", next_marker)
            else:
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("опрос MAX не удался: %s", error)
            await asyncio.sleep(5)
