import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from aiogram.exceptions import TelegramNetworkError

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
        self.sending_patch = patch('assignments.sending_allowed', return_value=True)
        self.sending_patch.start()
        self.session = RecordingSession()
        self.old_session = app.bot.session
        app.bot.session = self.session
        self.old_admins = config.ADMINS
        config.ADMINS = (900,)
        self.iso = (date.today() + timedelta(days=5)).isoformat()
        self.update_id = 0

    async def asyncTearDown(self):
        self.sending_patch.stop()
        app.bot.session = self.old_session
        config.ADMINS = self.old_admins
        self.path_patch.stop()
        self.tmp.cleanup()

    async def feed_callback(self, user_id, data, chat_id=None, message_id=100):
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
                    'message_id': message_id,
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
        sound_key = db.add_role(team['id'], '🎧', 'Звук', 1, key='sound')
        sound_role = db.role_by_key(team['id'], sound_key)
        db.update_role(team['id'], sound_role.key, slots=1)
        # Оставляем одну роль, чтобы сценарий был компактным.
        for role in db.roles_for_team(team['id']):
            if role.key != sound_role.key:
                db.delete_role(team['id'], role.key)

        # 2. Наполняем ростер: два ответственных и один стажёр.
        lead = db.add_person_by_tg_id(team['id'], 101)
        backup = db.add_person_by_tg_id(team['id'], 102)
        trainee = db.add_person_by_tg_id(team['id'], 103)
        db.set_skill(lead, sound_role.key, 'responsible')
        db.set_skill(backup, sound_role.key, 'responsible')
        db.set_skill(trainee, sound_role.key, 'trainee')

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
        self.assertIn('РАСПИСАНИЕ', channel_messages[0])

        # 6. Меняем описание — пост редактируется, участники получают уведомление.
        await self.feed_callback(900, f'sd:{self.iso}:{team["id"]}')
        await self.feed_text(900, 'Прийти за 30 минут')
        edits = [params for name, params in self.session.calls if name == 'EditMessageText']
        self.assertTrue(edits)
        self.assertIn('Прийти за 30 минут', edits[-1]['text'])
        self.assertTrue(any('обновлено' in t for t in self.sent_texts(102)))

    async def test_confirm_first_api_call_is_callback_answer_even_with_fsm_and_dm_failure(self):
        team_id = db.create_team('Команда A')
        db.set_team_curator(team_id, 900)
        db.set_main_service_day(team_id, date.fromisoformat(self.iso).weekday())
        sound = db.add_role(team_id, '🎧', 'Звук', 1, key='sound')
        uid = 321
        pid = db.add_person_by_tg_id(team_id, uid)
        db.set_skill(pid, sound, 'responsible')
        sid = db.create_schedule(team_id, self.iso)
        db.put_assignment(sid, sound, 0, pid, 'pending')
        row = db.assignments_of(sid)[0]

        ctx = app.dp.fsm.get_context(bot=app.bot, chat_id=uid, user_id=uid)
        await ctx.set_state('AddPerson:waiting')
        orig_make = self.session.make_request

        async def flaky_make(bot_obj, method, timeout=None):
            if type(method).__name__ == 'EditMessageText' and int(method.chat_id) == uid:
                raise TelegramNetworkError(method=method, message='network drop on dm edit')
            return await orig_make(bot_obj, method, timeout)

        self.session.calls.clear()
        with patch.object(self.session, 'make_request', side_effect=flaky_make):
            await self.feed_callback(uid, f'ans:{row["id"]}:yes', chat_id=uid)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertTrue(self.session.calls)
        self.assertEqual(self.session.calls[0][0], 'AnswerCallbackQuery')
        self.assertEqual(self.sent_texts(uid), [], 'таймаут правки не создаёт дубль личного сообщения')

    async def test_group_post_button_volunteer_without_start_syncs_existing_posts_only(self):
        team_id = db.create_team('Команда B')
        db.set_team_curator(team_id, 900)
        db.set_main_service_day(team_id, date.fromisoformat(self.iso).weekday())
        sound = db.add_role(team_id, '🎧', 'Звук', 2, key='sound')
        sid = db.create_schedule(team_id, self.iso)
        a = db.add_person_by_tg_id(team_id, 501)
        db.set_skill(a, sound, 'responsible')
        db.put_assignment(sid, sound, 0, a, 'confirmed')
        db.save_publication(sid, '-100555', 321, json.dumps({'participants': [], 'description': None, 'service_start': None, 'rendered_text': ''}))
        db.add_published_post(sid, 'tg', '-100666', '654')

        self.session.calls.clear()
        await self.feed_callback(909, f'pub:join:{sid}', chat_id=-100555, message_id=321)

        newcomer = db.get_person_by_tg_id(909)
        self.assertIsNotNone(newcomer)
        self.assertEqual(newcomer['team_id'], team_id)
        my_rows = [r for r in db.assignments_of(sid) if r['person_id'] == newcomer['id']]
        self.assertEqual(len(my_rows), 1)
        self.assertEqual(my_rows[0]['status'], 'confirmed')

        self.assertEqual(self.session.calls[0][0], 'AnswerCallbackQuery')
        self.assertFalse(self.sent_texts(-100555))
        self.assertFalse(self.sent_texts(-100666))
        edited = [(p['chat_id'], p['message_id']) for n, p in self.session.calls if n == 'EditMessageText']
        edited_str = [(str(c), m) for c, m in edited]
        self.assertIn(('-100555', 321), edited_str)
        self.assertIn(('-100666', 654), edited_str)




if __name__ == '__main__':
    unittest.main()
