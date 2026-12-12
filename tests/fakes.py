"""Минимальные фейки aiogram для модульных тестов хендлеров."""
from types import SimpleNamespace
from unittest.mock import AsyncMock


class FakeState:
    def __init__(self, data=None, state=None):
        self.data = dict(data or {})
        self.state = state

    async def get_data(self):
        return self.data

    async def update_data(self, **kwargs):
        self.data.update(kwargs)

    async def set_state(self, state):
        self.state = state

    async def clear(self):
        self.data = {}
        self.state = None


class FakeCallback:
    def __init__(self, user_id, data, message_id=1):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = data
        self.answers = []
        self.message = FakeMessage(message_id=message_id, user_id=user_id)

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))


class FakeMessage:
    def __init__(self, user_id, text="", chat_type="private", chat_id=None, message_id=1, **kwargs):
        self.from_user = SimpleNamespace(id=user_id, username=None, first_name="Тест")
        self.chat = SimpleNamespace(id=chat_id or user_id, type=chat_type)
        self.message_id = message_id
        self.text = text
        self.html_text = text or "текст"
        self.answers = []
        self.edit_text = AsyncMock()
        self.edit_reply_markup = AsyncMock()
        for key, value in kwargs.items():
            setattr(self, key, value)

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))
        return SimpleNamespace(message_id=self.message_id + 1)
