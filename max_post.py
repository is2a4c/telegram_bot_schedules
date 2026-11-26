"""Публикация постов о трансляциях в MAX через Bot API.

Ссылки распознаются по домену, поэтому порядок ввода не важен. Пост уходит
картинкой и inline-клавиатурой с кнопками-ссылками (как в MAX-канале); если
MAX не принял клавиатуру или изображение — тот же пост уходит с ссылками в
тексте.
"""
import asyncio
import re
import ssl
from urllib.parse import urlparse

import aiohttp

PROVIDERS = (("youtube", "YouTube"), ("rutube", "RuTube"), ("vk", "VK Видео"))
TITLES = dict(PROVIDERS)
ORDER = [key for key, _ in PROVIDERS]

URL_RE = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
_TRAILING = ").,;:!?»…"

MAX_IMAGE_BYTES = 50 * 1024 * 1024

# MAX отдаёт обновления по одному потоку: long polling канала и поиск chat_id
# не должны читать /updates одновременно, иначе marker одного съест событие
# другого.
updates_lock = asyncio.Lock()


class MaxError(Exception):
    pass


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
    исправить ссылку, просто прислав новую.
    """
    links, unknown = {}, []
    for raw in URL_RE.findall(text or ""):
        url = raw.rstrip(_TRAILING)
        provider = detect_provider(url)
        if provider:
            links[provider] = url
        elif url not in unknown:
            unknown.append(url)
    rest = " ".join(URL_RE.sub(" ", text or "").split())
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

    async def upload_media(self, data: bytes, upload_type: str = "image",
                           filename: str = "image.jpg",
                           content_type: str = "image/jpeg") -> str:
        if upload_type == "image" and len(data) > MAX_IMAGE_BYTES:
            raise MaxError("картинка больше 50 МБ")
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{self.api_url}/uploads", params={"type": upload_type},
                headers=headers, ssl=self._ssl(),
            ) as response:
                payload = await self._json(response)
                url = payload.get("url") if isinstance(payload, dict) else None
                if response.status != 200 or not url:
                    raise MaxError(_error(payload, response.status))
            form = aiohttp.FormData()
            form.add_field("data", data, filename=filename, content_type=content_type)
            async with session.post(url, data=form, headers=headers) as response:
                payload = await self._json(response)
                token = _upload_token(payload)
                if response.status != 200 or not token:
                    raise MaxError(_error(payload, response.status))
                return token

    async def upload_image(self, data: bytes, filename: str = "image.jpg",
                           content_type: str = "image/jpeg") -> str:
        return await self.upload_media(data, "image", filename, content_type)

    async def updates(self, marker=None, timeout: int = 30, types: str = "",
                      limit: int = 100):
        """Одна порция обновлений: (updates, marker для следующего запроса)."""
        params = {"limit": limit, "timeout": timeout}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = types
        timeout_total = aiohttp.ClientTimeout(total=timeout + 20)
        async with updates_lock:
            async with aiohttp.ClientSession(timeout=timeout_total) as session:
                async with session.get(
                    f"{self.api_url}/updates", params=params,
                    headers={"Authorization": self.token}, ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
        if status != 200:
            raise MaxError(_error(payload, status))
        if not isinstance(payload, dict):
            return [], None
        return payload.get("updates") or [], payload.get("marker")

    async def subscriptions(self) -> list:
        """Список вебхук-подписок бота."""
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{self.api_url}/subscriptions", headers=headers, ssl=self._ssl(),
            ) as response:
                payload = await self._json(response)
                if response.status != 200 or not isinstance(payload, dict):
                    raise MaxError(_error(payload, response.status))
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
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{self.api_url}/subscriptions", headers=headers, json=body,
                ssl=self._ssl(),
            ) as response:
                payload = await self._json(response)
                status = response.status
        if status != 200 or (isinstance(payload, dict) and payload.get("success") is False):
            raise MaxError(_error(payload, status))
        return payload if isinstance(payload, dict) else {}

    async def unsubscribe(self, url: str) -> dict:
        """DELETE /subscriptions?url=..."""
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            async with session.delete(
                f"{self.api_url}/subscriptions", params={"url": url},
                headers=headers, ssl=self._ssl(),
            ) as response:
                payload = await self._json(response)
                status = response.status
        if status != 200 or (isinstance(payload, dict) and payload.get("success") is False):
            raise MaxError(_error(payload, status))
        return payload if isinstance(payload, dict) else {}

    async def video_details(self, token: str) -> dict:
        """Прямые ссылки на видео: GET /videos/{token}."""
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{self.api_url}/videos/{token}", headers=headers, ssl=self._ssl(),
            ) as response:
                payload = await self._json(response)
                if response.status != 200 or not isinstance(payload, dict):
                    raise MaxError(_error(payload, response.status))
                return payload

    async def send(self, chat_id, body: dict) -> dict:
        headers = {"Authorization": self.token}
        async with aiohttp.ClientSession() as session:
            for attempt in range(4):
                async with session.post(
                    f"{self.api_url}/messages", params={"chat_id": chat_id},
                    headers=headers, json=body, ssl=self._ssl(),
                ) as response:
                    payload = await self._json(response)
                    status = response.status
                code = payload.get("code") if isinstance(payload, dict) else ""
                # MAX обрабатывает загруженный файл не сразу.
                if code == "attachment.not.ready" and attempt < 3:
                    await asyncio.sleep(0.7 * (2 ** attempt))
                    continue
                if status != 200 or (isinstance(payload, dict) and payload.get("success") is False):
                    raise MaxError(_error(payload, status))
                return payload
        raise MaxError("MAX не принял сообщение")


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
        except MaxError:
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
        except MaxError:
            pass
    body = message_body(text, links, "", False, True)
    payload = await client.send(chat_id, body)
    return payload, image_note + "ссылки в тексте"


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


async def find_channel(token: str, api_url: str, timeout: int = 60, ca_file: str = ""):
    """chat_id канала из события bot_added (бот только что добавлен в канал)."""
    client = MaxClient(token, api_url, ca_file)
    headers = {"Authorization": token}
    timeout_total = aiohttp.ClientTimeout(total=timeout + 20)
    async with updates_lock:
        async with aiohttp.ClientSession(timeout=timeout_total) as session:
            async with session.get(
                f"{client.api_url}/updates",
                params={"limit": 100, "timeout": timeout},
                headers=headers, ssl=client._ssl(),
            ) as response:
                payload = await client._json(response)
                if response.status != 200:
                    raise MaxError(_error(payload, response.status))
    for update in payload.get("updates", []):
        if update.get("update_type") == "bot_added" and update.get("is_channel"):
            return update.get("chat_id")
    return None
