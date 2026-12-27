"""Публикация постов о трансляциях в MAX через Bot API.

Ссылки распознаются по домену, поэтому порядок ввода не важен. Пост уходит
картинкой и inline-клавиатурой с кнопками-ссылками (как в MAX-канале); если
MAX не принял клавиатуру или изображение — тот же пост уходит с ссылками в
тексте.
"""
import asyncio
import contextlib
import logging
import re
import ssl
from typing import Optional
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger(__name__)

PROVIDERS = (("youtube", "YouTube"), ("rutube", "RuTube"), ("vk", "VK Видео"))
TITLES = dict(PROVIDERS)
ORDER = [key for key, _ in PROVIDERS]

URL_RE = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
_TRAILING = ").,;:!?»…"

MAX_IMAGE_BYTES = 50 * 1024 * 1024
RATE_LIMIT_INTERVAL = 0.55
UPLOAD_ALLOWED_DOMAINS = ("max.ru", "okcdn.ru", "mycdn.me")
UPLOAD_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
ATTACHMENT_NOT_READY_DELAYS = (5, 10, 15, 20, 25, 30, 30)

# MAX отдаёт обновления по одному потоку: long polling канала и поиск chat_id
# не должны читать /updates одновременно, иначе marker одного съест событие
# другого.
updates_lock = asyncio.Lock()

# Лимит MAX — не более 2 сообщений в секунду в один чат. Общий реестр на модуль,
# чтобы разные экземпляры MaxClient с одним токеном делили паузу.
_send_locks: dict[str, asyncio.Lock] = {}
_send_last: dict[str, float] = {}


class MaxError(Exception):
    def __init__(self, message: str, status: int = 0, retry_after: float = 0.0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class MaxAttachmentNotReady(MaxError):
    pass


@contextlib.asynccontextmanager
async def _chat_rate_slot(chat_id):
    """Лимит MAX не более 2 сообщений/с на чат: сериализует отправку на этот chat_id.

    Метка старта фиксируется в момент выхода к HTTP-запросу, а лок держится до конца
    запроса — следующий старт на этом чате гарантированно не раньше интервала.
    """
    key = str(chat_id)
    loop = asyncio.get_running_loop()
    lock = _send_locks.get(key)
    if lock is None or getattr(lock, "_loop", None) not in (None, loop):
        lock = asyncio.Lock()
        _send_locks[key] = lock
    async with lock:
        last = _send_last.get(key)
        if last is not None:
            while True:
                wait = RATE_LIMIT_INTERVAL - (loop.time() - last)
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
        _send_last[key] = loop.time()
        yield


def _retry_after(response, payload) -> float:
    raw = response.headers.get("Retry-After")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    if isinstance(payload, dict):
        try:
            return max(0.0, float(payload.get("retry_after") or 0))
        except (TypeError, ValueError):
            pass
    return 0.0


def _network_error(error: Exception, action: str) -> MaxError:
    detail = str(error) or type(error).__name__
    return MaxError(f"сеть MAX ({action}): {detail}")


def detect_provider(url: str) -> str:
    """youtube | rutube | vk | '' — по домену ссылки."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube"
    if host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com"):
        return "youtube"
    if host == "rutube.ru" or host.endswith(".rutube.ru"):
        return "rutube"
    if host in ("vk.com", "vk.ru", "vkvideo.ru") or host.endswith((".vk.com", ".vk.ru", ".vkvideo.ru")):
        return "vk"
    return ""


def split_message(text: str):
    """(ссылки по провайдерам, текст без ссылок, нераспознанные ссылки).

    Одна ссылка на провайдер: повторная заменяет прежнюю — так оператор может
    исправить ссылку, просто прислав новую. Переносы строк сохраняются.
    """
    links, unknown = {}, []
    for raw in URL_RE.findall(text or ""):
        url = raw.rstrip(_TRAILING)
        provider = detect_provider(url)
        if provider:
            links[provider] = url
        elif url not in unknown:
            unknown.append(url)
    cleaned = re.sub(r"[ \t]+", " ", URL_RE.sub(" ", text or ""))
    rest = "\n".join(line.strip() for line in cleaned.split("\n")).strip()
    return links, rest, unknown


def link_rows(links: dict) -> list:
    """Пары (подпись, url): по две в ряд, VK Видео — во втором."""
    rows, line = [], []
    for key in ORDER:
        if key not in links:
            continue
        line.append((TITLES[key], links[key]))
        if len(line) == 2:
            rows.append(line)
            line = []
    if line:
        rows.append(line)
    return rows


def keyboard(links: dict) -> dict:
    """MAX inline-клавиатура с теми же рядами, что и в Telegram."""
    buttons = [
        [{"type": "link", "text": text, "url": url} for text, url in row]
        for row in link_rows(links)
    ]
    return {"type": "inline_keyboard", "payload": {"buttons": buttons}}


def message_body(text: str, links: dict, image_token: str = "",
                 with_keyboard: bool = True, links_in_text: bool = False) -> dict:
    text = (text or "")[:3500]  # MAX принимает до 4000 символов
    if links_in_text and links:
        tail = "\n".join(f"{TITLES[k]}: {links[k]}" for k in ORDER if k in links)
        text = f"{text}\n\n{tail}".strip() if text else tail
    body = {}
    if text:
        body["text"] = text
    attachments = []
    if image_token:
        attachments.append({"type": "image", "payload": {"token": image_token}})
    if with_keyboard and links:
        attachments.append(keyboard(links))
    if attachments:
        body["attachments"] = attachments
    return body


def _error(payload, status: int) -> str:
    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("code")
        if message:
            return f"{message} (HTTP {status})" if isinstance(message, str) else f"HTTP {status}"
    return f"HTTP {status}"


def _upload_token(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    if isinstance(payload.get("token"), str):
        return payload["token"]
    photos = payload.get("photos")
    if isinstance(photos, dict):
        if isinstance(photos.get("token"), str):
            return photos["token"]
        ids = photos.get("photoIds", photos)
        if isinstance(ids, dict):
            for value in ids.values():
                if isinstance(value, dict) and isinstance(value.get("token"), str):
                    return value["token"]
                if isinstance(value, str):
                    return value
    return ""


def message_id(payload) -> str:
    """mid из ответа POST /messages (SendMessageResult)."""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if not isinstance(message, dict):
        return ""
    body = message.get("body")
    if not isinstance(body, dict):
        return ""
    return str(body.get("mid") or "")


class MaxClient:
    def __init__(self, token: str, api_url: str, ca_file: str = ""):
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.ca_file = ca_file

    def _ssl(self):
        return ssl.create_default_context(cafile=self.ca_file) if self.ca_file else True

    async def _json(self, response):
        try:
            return await response.json(content_type=None)
        except Exception:
            return {}

    def _headers(self) -> dict:
        return {"Authorization": self.token}

    def _check_upload_url(self, url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        base_host = (urlparse(self.api_url).hostname or "").lower().rstrip(".")
        if not host:
            raise ValueError("MAX upload URL без хоста")
        allowed_host = (
            host == base_host
            or host in UPLOAD_LOOPBACK_HOSTS
            or any(
                host == domain or host.endswith(f".{domain}")
                for domain in UPLOAD_ALLOWED_DOMAINS
            )
        )
        if not allowed_host:
            raise ValueError(f"MAX upload URL с недопустимым хостом: {host}")
        is_loopback_http = parsed.scheme == "http" and host in UPLOAD_LOOPBACK_HOSTS
        if parsed.scheme != "https" and not is_loopback_http:
            raise ValueError(f"MAX upload URL требует https: {host}")

    async def upload_media(self, data: bytes, upload_type: str = "image",
                           filename: str = "image.jpg",
                           content_type: str = "image/jpeg") -> str:
        if upload_type == "image" and len(data) > MAX_IMAGE_BYTES:
            raise MaxError("картинка больше 50 МБ")
        timeout = aiohttp.ClientTimeout(total=120)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{self.api_url}/uploads", params={"type": upload_type},
                    headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    url = payload.get("url") if isinstance(payload, dict) else None
                    if response.status != 200 or not url:
                        raise MaxError(_error(payload, response.status), status=response.status)
                self._check_upload_url(str(url))
                form = aiohttp.FormData()
                form.add_field("data", data, filename=filename, content_type=content_type)
                async with session.post(
                    str(url), data=form, headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    token = _upload_token(payload)
                    if response.status != 200 or not token:
                        raise MaxError(_error(payload, response.status), status=response.status)
                    return token
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "uploads") from error

    async def get_me(self) -> dict:
        """Информация о боте: GET /me (user_id бота для отсечения своих сообщений)."""
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    f"{self.api_url}/me", headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "GET /me") from error
        if status != 200 or not isinstance(payload, dict):
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def upload_image(self, data: bytes, filename: str = "image.jpg",
                           content_type: str = "image/jpeg") -> str:
        return await self.upload_media(data, "image", filename, content_type)

    async def updates(self, marker=None, timeout: int = 30, types=None,
                      limit: int = 100):
        """Одна порция обновлений: (updates, marker для следующего запроса)."""
        params = {"limit": limit, "timeout": timeout}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = types if isinstance(types, str) else ",".join(str(t) for t in types)
        timeout_total = aiohttp.ClientTimeout(total=timeout + 20)
        try:
            async with updates_lock:
                async with aiohttp.ClientSession(timeout=timeout_total) as session:
                    async with session.get(
                        f"{self.api_url}/updates", params=params,
                        headers=self._headers(), ssl=self._ssl(),
                    ) as response:
                        payload = await self._json(response)
                        status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "updates") from error
        if status != 200:
            raise MaxError(_error(payload, status), status=status)
        if not isinstance(payload, dict):
            return [], None
        return payload.get("updates") or [], payload.get("marker")

    async def subscriptions(self) -> list:
        """Список вебхук-подписок бота."""
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    f"{self.api_url}/subscriptions", headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "subscriptions") from error
        if status != 200 or not isinstance(payload, dict):
            raise MaxError(_error(payload, status), status=status)
        return payload.get("subscriptions") or []

    async def subscribe(self, url: str, secret: str = "",
                        update_types=None) -> dict:
        """POST /subscriptions: обновления приходят на url по HTTPS."""
        if not url.lower().startswith("https://"):
            raise MaxError("URL вебхука должен начинаться с https://")
        body = {"url": url}
        if secret:
            body["secret"] = secret
        if update_types:
            body["update_types"] = list(update_types)
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{self.api_url}/subscriptions", headers=self._headers(), json=body,
                    ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "subscribe") from error
        if status != 200 or not isinstance(payload, dict) or payload.get("success") is not True:
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def unsubscribe(self, url: str) -> dict:
        """DELETE /subscriptions?url=..."""
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.delete(
                    f"{self.api_url}/subscriptions", params={"url": url},
                    headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "unsubscribe") from error
        if status != 200 or not isinstance(payload, dict) or payload.get("success") is not True:
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def video_details(self, token: str) -> dict:
        """Прямые ссылки на видео: GET /videos/{token}."""
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    f"{self.api_url}/videos/{token}", headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "video_details") from error
        if status != 200 or not isinstance(payload, dict):
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def send(self, chat_id, body: dict) -> dict:
        timeout = aiohttp.ClientTimeout(total=60)
        not_ready_idx = 0
        attempt = 0
        max_attempts = 4
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                while True:
                    async with _chat_rate_slot(chat_id):
                        async with session.post(
                            f"{self.api_url}/messages", params={"chat_id": chat_id},
                            headers=self._headers(), json=body, ssl=self._ssl(),
                        ) as response:
                            payload = await self._json(response)
                            status = response.status
                            retry_after = _retry_after(response, payload)
                    code = payload.get("code") if isinstance(payload, dict) else ""
                    # MAX обрабатывает загруженный файл не сразу; видео может готовиться ~минуту.
                    if code == "attachment.not.ready":
                        if not_ready_idx >= len(ATTACHMENT_NOT_READY_DELAYS):
                            raise MaxAttachmentNotReady(
                                "вложение MAX не готово после ожидания (attachment.not.ready)",
                                status=status,
                            )
                        delay = ATTACHMENT_NOT_READY_DELAYS[not_ready_idx]
                        not_ready_idx += 1
                        await asyncio.sleep(delay)
                        continue
                    if status == 429:
                        attempt += 1
                        if attempt >= max_attempts:
                            raise MaxError(_error(payload, status), status=status,
                                           retry_after=retry_after)
                        await asyncio.sleep(retry_after or 1.0)
                        continue
                    if status in (502, 503, 504):
                        attempt += 1
                        if attempt >= max_attempts:
                            raise MaxError(_error(payload, status), status=status)
                        await asyncio.sleep(min(float(2 ** (attempt - 1)), 4.0))
                        continue
                    if status != 200 or not isinstance(payload, dict) or payload.get("success") is False:
                        raise MaxError(_error(payload, status), status=status, retry_after=retry_after)
                    if not message_id(payload):
                        raise MaxError("MAX не вернул mid отправленного сообщения", status=status)
                    return payload
        except MaxError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            log.warning(
                "MAX POST /messages: сеть/таймаут (%s); сообщение могло быть доставлено, "
                "повтор внутри send не выполняется", error,
            )
            raise _network_error(error, "POST /messages") from error

    async def edit_message(self, message_id: str, text: str, buttons: Optional[list] = None,
                           attachments: Optional[list] = None) -> dict:
        body = {"text": (text or "")[:4000], "notify": False}
        if attachments is not None:
            body["attachments"] = attachments
        elif buttons is not None:
            body["attachments"] = (
                [{"type": "inline_keyboard", "payload": {"buttons": buttons}}]
                if buttons else []
            )
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.put(
                    f"{self.api_url}/messages", params={"message_id": message_id},
                    headers=self._headers(), json=body, ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "edit_message") from error
        if status != 200 or not isinstance(payload, dict) or payload.get("success") is not True:
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def answer_callback(self, callback_id: str, notification: str) -> dict:
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{self.api_url}/answers", params={"callback_id": callback_id},
                    headers=self._headers(), json={"notification": (notification or "")[:200]},
                    ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "answer_callback") from error
        if status != 200 or not isinstance(payload, dict) or payload.get("success") is not True:
            raise MaxError(_error(payload, status), status=status)
        return payload

    async def delete_message(self, message_id: str) -> dict:
        timeout = aiohttp.ClientTimeout(total=60)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.delete(
                    f"{self.api_url}/messages", params={"message_id": message_id},
                    headers=self._headers(), ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _network_error(error, "delete_message") from error
        if status != 200 or not isinstance(payload, dict) or payload.get("success") is not True:
            raise MaxError(_error(payload, status), status=status)
        return payload


async def publish(token: str, api_url: str, chat_id, text: str, links: dict,
                  image=None, filename: str = "image.jpg",
                  content_type: str = "image/jpeg", ca_file: str = ""):
    """Опубликовать пост. Возвращает (ответ MAX, чем опубликовано)."""
    client = MaxClient(token, api_url, ca_file)
    image_token = ""
    image_note = ""
    if image:
        try:
            image_token = await client.upload_image(image, filename, content_type)
        except MaxError as error:
            log.warning("MAX: не удалось загрузить изображение: %s", error)
            image_note = "без картинки — MAX не принял изображение; "
    attempts = [
        (True, False),
        (False, True),
    ]
    for with_keyboard, links_in_text in attempts:
        body = message_body(text, links, image_token, with_keyboard, links_in_text)
        try:
            payload = await client.send(chat_id, body)
            if with_keyboard:
                mode = "картинка и кнопки" if image_token else "кнопки"
            else:
                mode = "ссылки в тексте"
            return payload, image_note + mode
        except MaxAttachmentNotReady as error:
            raise MaxError(
                "Изображение ещё обрабатывается в MAX (дольше двух минут) — "
                "пост не отправлен без картинки, повтори публикацию позже"
            ) from error
        except MaxError as error:
            log.warning("MAX: формат (%s, ссылки в тексте=%s) отклонён: %s",
                        with_keyboard, links_in_text, error)
    body = message_body(text, links, "", False, True)
    payload = await client.send(chat_id, body)
    return payload, image_note + "ссылки в тексте"


async def find_channel(token: str, api_url: str, timeout: int = 60, ca_file: str = ""):
    """Одиночный поиск chat_id по bot_added вне работающего poll_max.

    Для штатного режима используйте mirror.find_max_channel: он не дерётся
    за /updates с активным long polling.
    """
    client = MaxClient(token, api_url, ca_file)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    marker = None
    while loop.time() < deadline:
        req_timeout = int(max(1, min(10, deadline - loop.time())))
        updates, next_marker = await client.updates(marker, timeout=req_timeout,
                                                    types="bot_added")
        if next_marker is not None:
            marker = next_marker
        for update in updates:
            if update.get("update_type") == "bot_added":
                return update.get("chat_id")
    return None
