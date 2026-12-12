import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.client.session.base import BaseSession
from aiogram.types import Chat, Message, Update, User

import app
import bot
import config
import db


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.next_message_id = 500

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        self.calls.append((name, method.model_dump(exclude_none=True)))
        if name == 'SendMessage':
            self.next_message_id += 1
            chat_id = method.chat_id if isinstance(method.chat_id, int) else int(method.chat_id)
            return Message(
                message_id=self.next_message_id,
                date=datetime.now(),
                chat=Chat(id=chat_id, type='supergroup' if chat_id < 0 else 'private'),
                text=method.text,
            )
        if name == 'GetMe':
            return User(id=1, is_bot=True, first_name='Bot', username='test_bot')
        return True

    async def stream_content(self, *args, **kwargs):
        yield b''

    async def close(self):
        return None


class EndToEndScheduleFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'e2e.db'))
        self.path_patch.start()
        db.init()
        if not app.dp.sub_routers:
            bot.setup_routers(app.dp)
        self.session = RecordingSession()
        self.old_session = app.bot.session
        app.bot.session = self.session
        self.old_admins = config.ADMINS
        config.ADMINS = (900,)
        self.iso = (date.today() + timedelta(days=5)).isoformat()
        self.update_id = 0

    async def asyncTearDown(self):
        app.bot.session = self.old_session
        config.ADMINS = self.old_admins
        self.path_patch.stop()
        self.tmp.cleanup()

    async def feed_callback(self, user_id, data, chat_id=None):
        self.update_id += 1
        chat_id = chat_id if chat_id is not None else user_id
        update = Update(
            update_id=self.update_id,
            callback_query={
                'id': f'cb{self.update_id}',
                'from': {'id': user_id, 'is_bot': False, 'first_name': 'U'},
                'chat_instance': 'ci',
                'data': data,
                'message': {
                    'message_id': 100,
                    'date': int(datetime.now().timestamp()),
                    'chat': {'id': chat_id, 'type': 'private' if chat_id > 0 else 'supergroup'},
                    'text': 'экран',
                },
            },
        )
        await app.dp.feed_update(app.bot, update)

    async def feed_text(self, user_id, text, chat_id=None):
        self.update_id += 1
        chat_id = chat_id if chat_id is not None else user_id
        update = Update(
            update_id=self.update_id,
            message={
                'message_id': self.update_id,
                'date': int(datetime.now().timestamp()),
                'chat': {'id': chat_id, 'type': 'private' if chat_id > 0 else 'supergroup'},
                'from': {'id': user_id, 'is_bot': False, 'first_name': 'U'},
                'text': text,
            },
        )
        await app.dp.feed_update(app.bot, update)

    def sent_texts(self, chat_id):
        return [
            params['text'] for name, params in self.session.calls
            if name == 'SendMessage' and int(params['chat_id']) == chat_id
        ]

    async def test_full_schedule_lifecycle_via_dispatcher(self):
        # 1. Суперадмин создаёт команду через кнопку и текстовый ввод.
        await self.feed_callback(900, 'team_add')
        await self.feed_text(900, 'Молодёжка')
        team = db.get_team(1)
        self.assertEqual(team['name'], 'Молодёжка')
        db.set_team_curator(team['id'], 900)
        db.set_setting(team['id'], 'publish_chat', '-100777')
        sound = db.role_by_key(team['id'], 'sound')
        db.update_role(team['id'], sound.key, slots=1)
        # Оставляем одну роль, чтобы сценарий был компактным.
        for role in db.roles_for_team(team['id']):
            if role.key != sound.key:
                db.delete_role(team['id'], role.key)

        # 2. Наполняем ростер: два ответственных и один стажёр.
        lead = db.add_person_by_tg_id(team['id'], 101)
        backup = db.add_person_by_tg_id(team['id'], 102)
        trainee = db.add_person_by_tg_id(team['id'], 103)
        db.set_skill(lead, sound.key, 'responsible')
        db.set_skill(backup, sound.key, 'responsible')
        db.set_skill(trainee, sound.key, 'trainee')

        # 3. Собираем расписание кнопкой и рассылаем вопросы.
        await self.feed_callback(900, f'tm:{team["id"]}')
        await self.feed_callback(900, f'mk:{self.iso}')
        await self.feed_callback(900, f'as:{self.iso}')
        rows = db.assignments_of(db.get_schedule(team['id'], self.iso)['id'])
        self.assertEqual(len(rows), 2)
        responsible = next(r for r in rows if r['kind'] == 'responsible')
        trainee_row = next(r for r in rows if r['kind'] == 'trainee')
        self.assertIsNotNone(responsible['asked_at'])
        self.assertIsNotNone(trainee_row['asked_at'])

        # 4. Ответственный отказывается — бот просит запасного.
        await self.feed_callback(responsible['tg_id'], f"ans:{responsible['id']}:no")
        updated = db.assignments_of(responsible['schedule_id'])
        responsible = next(r for r in updated if r['kind'] == 'responsible')
        self.assertEqual(responsible['person_id'], backup)
        self.assertEqual(responsible['status'], 'pending')

        # 5. Запасной подтверждает, затем публикуем расписание кнопкой.
        await self.feed_callback(102, f"ans:{responsible['id']}:yes")
        self.assertEqual(db.get_assignment(responsible['id'])['status'], 'confirmed')
        await self.feed_callback(900, f'pb:{self.iso}')
        sched = db.get_schedule(team['id'], self.iso)
        self.assertEqual(sched['status'], 'published')
        self.assertIsNotNone(sched['published_message_id'])
        channel_messages = self.sent_texts(-100777)
        self.assertEqual(len(channel_messages), 1)
        self.assertIn('РАСПИСАНИЕ НА', channel_messages[0])

        # 6. Меняем описание — пост редактируется, участники получают уведомление.
        await self.feed_callback(900, f'sd:{self.iso}:{team["id"]}')
        await self.feed_text(900, 'Прийти за 30 минут')
        edits = [params for name, params in self.session.calls if name == 'EditMessageText']
        self.assertTrue(edits)
        self.assertIn('Прийти за 30 минут', edits[-1]['text'])
        self.assertTrue(any('обновлено' in t for t in self.sent_texts(102)))


if __name__ == '__main__':
    unittest.main()
