"""Регрессионные тесты на баг «нажал подтвердить — бот игнорит / не засчитал»."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError

import app
import assignments
import config
import db
from handlers import common as common_handler
from handlers import schedules as schedules_handler
from notifications import local_now


class FakeCbMessage:
    def __init__(self, chat_id, message_id=50, text='Вопрос', events=None, fail_edit=None):
        self.chat = SimpleNamespace(id=chat_id, type='private')
        self.message_id = message_id
        self.html_text = text
        self.events = events
        self.fail_edit = fail_edit
        self.edits = []
        self.sent_texts = []

    async def edit_text(self, text, **kwargs):
        if self.events is not None:
            self.events.append('edit_msg')
        self.edits.append((text, kwargs))
        if self.fail_edit is not None:
            raise self.fail_edit
        return True

    async def edit_reply_markup(self, **kwargs):
        return True

    async def answer(self, text, **kwargs):
        self.sent_texts.append(text)
        return SimpleNamespace(message_id=self.message_id + 100, text=text)


class FakeCb:
    def __init__(self, user_id, data, chat_id=None, message_id=50, text='Вопрос', events=None, fail_edit=None):
        self.from_user = SimpleNamespace(id=user_id, username=f'u{user_id}', first_name='Имя')
        self.data = data
        self.message = FakeCbMessage(chat_id or user_id, message_id, text, events, fail_edit)
        self.answers = []

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers.append((text, show_alert))


class ConfirmRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.words = db.add_role(self.team, '🔠', 'Слова', 1, key='words')
        db.set_team_curator(self.team, 900)
        self.p1 = self._person('Аня', 101, 'sound')
        self.p2 = self._person('Боря', 102, 'sound')
        self.p3 = self._person('Вика', 103, 'words')
        self.iso = (local_now().date() + timedelta(days=3)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(self.sid, 'polling')
        db.set_setting(self.team, 'publish_chat', '-1001')

        self.events = []
        self.sent = []
        self.tg_edits = []

        async def fake_send(chat_id, text, **kwargs):
            self.events.append('send_msg')
            self.sent.append((chat_id, text, kwargs))
            return SimpleNamespace(message_id=500 + len(self.sent))

        async def fake_edit_post(text, chat_id, message_id, **kwargs):
            self.events.append('edit_post')
            self.tg_edits.append((text, chat_id, message_id, kwargs))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=fake_send),
            patch.object(app.bot, 'edit_message_text', side_effect=fake_edit_post),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()),
            patch.object(assignments, 'sending_allowed', return_value=True),
            patch.object(config, 'ADMINS', {900}),
        ]
        for p in self.patches:
            p.start()
        for name in ('answer_lock', '_question_lock', '_poll_lock', '_reminder_lock', '_send_poll_lock', '_publish_lock'):
            setattr(assignments, name, asyncio.Lock())
        common_handler.PENDING_GROUP_LINK.clear()
        common_handler.PENDING_TOPIC_PICK.clear()
        common_handler.PENDING_TOPIC_NAME.clear()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    def _person(self, name, tg_id, role_key, mastery='responsible'):
        pid = db.add_person_by_tg_id(self.team, tg_id)
        db.rename(pid, name)
        db.set_skill(pid, role_key, mastery)
        return pid

    async def test_cb_answer_sent_before_any_network_or_side_effect(self):
        aid = self._row(self.sound, self.p1)['id']
        cb = FakeCb(101, f'ans:{aid}:yes', events=self.events)
        await assignments.on_answer(cb)

        self.assertEqual(cb.answers[0], ('Записал ✅', False))
        self.assertIn('edit_msg', self.events)
        self.assertEqual(db.get_assignment(aid)['status'], 'confirmed')

    def _row(self, role_key, pid, status='pending'):
        db.put_assignment(self.sid, role_key, 0, pid, status, kind='responsible')
        return next(a for a in db.assignments_of(self.sid) if a['role'] == role_key and a['slot'] == 0)

    async def test_answer_records_cb_answer_before_edit_and_notify(self):
        row = self._row(self.sound, self.p1)
        order = []
        orig_answer = FakeCb.answer

        async def spy_answer(cb, text=None, show_alert=False, **kw):
            order.append('cb.answer')
            return await orig_answer(cb, text, show_alert, **kw)

        with patch.object(FakeCb, 'answer', spy_answer), \
                patch.object(assignments, 'notify_team', new=AsyncMock(side_effect=lambda *a, **k: order.append('notify_team'))):
            cb = FakeCb(101, f'ans:{row["id"]}:yes', events=order)
            await assignments.on_answer(cb)

        self.assertEqual(order[0], 'cb.answer')
        self.assertLess(order.index('cb.answer'), order.index('edit_msg'))
        self.assertLess(order.index('cb.answer'), order.index('notify_team'))
        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')

    async def test_network_error_on_dm_edit_does_not_create_duplicate_and_syncs_post(self):
        row = self._row(self.sound, self.p1)
        net_err = TelegramNetworkError(method=SimpleNamespace(), message='timeout')
        cb = FakeCb(101, f'ans:{row["id"]}:yes', fail_edit=net_err)
        await assignments.on_answer(cb)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertEqual(cb.answers[-1][0], 'Записал ✅')
        fallback = [t for c, t, _ in self.sent if c == 101 and 'Записал' in t]
        self.assertEqual(fallback, [], 'таймаут правки не должен создавать дубль ответа')

    async def test_server_error_during_post_sync_does_not_undo_or_silence_confirm(self):
        row = self._row(self.sound, self.p1)
        server_err = TelegramServerError(method=SimpleNamespace(), message='Bad Gateway')
        cb = FakeCb(101, f'ans:{row["id"]}:yes')
        with patch.object(assignments, 'sync_published_schedule', new=AsyncMock(side_effect=server_err)):
            await assignments.on_answer(cb)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertEqual(cb.answers[-1], ('Записал ✅', False))

    async def test_repeat_yes_on_old_duplicate_message_is_idempotent_and_friendly(self):
        row = self._row(self.sound, self.p1)
        first = FakeCb(101, f'ans:{row["id"]}:yes', message_id=11)
        second = FakeCb(101, f'ans:{row["id"]}:yes', message_id=22)
        with patch.object(assignments, 'notify_team', new=AsyncMock()), \
                patch.object(assignments, '_ask_ready_trainees', new=AsyncMock(return_value=0)):
            await assignments.on_answer(first)
            await assignments.on_answer(second)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
        self.assertEqual(second.answers[-1], ('Ты уже записан ✅', False))
        signals = [
            s for s in db.signals_for_role(self.team, self.sound)
            if s['kind'] == 'confirm' and s['person_id'] == self.p1
        ]
        self.assertEqual(len(signals), 1)
        self.assertIn('Записал', second.message.edits[-1][0])

    async def test_old_button_after_slot_given_to_other_never_confirms_different_slot(self):
        r1 = self._row(self.sound, self.p1)
        db.put_assignment(self.sid, self.sound, 0, self.p2, 'confirmed')
        # У нажавшего есть другое pending назначение на ту же роль — старый баг подтверждал его
        db.update_role(self.team, self.sound, slots=2)
        db.put_assignment(self.sid, self.sound, 1, self.p1, 'pending', kind='responsible')

        cb = FakeCb(101, f'ans:{r1["id"]}:yes')
        await assignments.on_answer(cb)

        self.assertEqual(db.get_assignment(r1['id'])['person_id'], self.p2)
        self.assertEqual(db.get_assignment(r1['id'])['status'], 'confirmed')
        other_slot = next(a for a in db.assignments_of(self.sid) if a['slot'] == 1 and a['kind'] == 'responsible')
        self.assertEqual(other_slot['status'], 'pending')
        self.assertTrue(any('неактуален' in (a[0] or '') for a in cb.answers))

    async def test_decline_after_confirm_via_inline_button_releases_slot_and_syncs(self):
        row = self._row(self.sound, self.p1, status='confirmed')
        published_post = await self._publish_minimal(row)

        cb = FakeCb(101, f'ans:{row["id"]}:no', message_id=51)
        with patch.object(assignments, 'ask_next_replacement', new=AsyncMock(return_value=False)) as repl:
            await assignments.on_answer(cb)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'vacant')
        self.assertIsNone(db.get_assignment(row['id'])['person_id'])
        repl.assert_awaited_once()
        self.assertIn(self.p1, db.declined_people(self.sid))
        self.assertTrue(self.tg_edits, 'пост расписания должен быть отредактирован при отмене подтверждения')
        self.assertEqual(cb.answers[-1][1], False)
        self.assertIsNotNone(published_post)

    async def test_cant_serve_cancels_confirmed_participation_when_single_item(self):
        row = self._row(self.sound, self.p1, status='confirmed')
        incoming = SimpleNamespace(
            from_user=SimpleNamespace(id=101),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=88)),
        )
        with patch.object(assignments, 'ask_next_replacement', new=AsyncMock(return_value=False)) as repl:
            await assignments._handle_cant_serve(incoming)

        self.assertEqual(db.get_assignment(row['id'])['status'], 'vacant')
        self.assertIn(self.p1, db.declined_people(self.sid))
        repl.assert_awaited_once()
        self.assertTrue(incoming.answer.await_count)

    async def test_cant_serve_multiple_items_asks_choice_instead_of_random_first(self):
        db.update_role(self.team, self.sound, slots=2)
        r1 = self._row(self.sound, self.p1)
        db.put_assignment(self.sid, self.words, 0, self.p3, 'confirmed')
        # Добавим второе pending назначение p1 через другой вид слота в combine роли — используем poll
        poll_id = db.create_poll(self.sid, self.words, self.p1, kind='responsible')
        incoming = SimpleNamespace(
            from_user=SimpleNamespace(id=101),
            answer=AsyncMock(return_value=SimpleNamespace(message_id=88)),
        )
        await assignments._handle_cant_serve(incoming)

        self.assertEqual(db.get_assignment(r1['id'])['status'], 'pending')
        self.assertEqual(db.get_poll(poll_id)['status'], 'pending')
        text, kwargs = incoming.answer.await_args_list[-1].args[0], incoming.answer.await_args_list[-1].kwargs
        self.assertIn('Выбери', text)
        buttons = [b for row_b in kwargs['reply_markup'].inline_keyboard for b in row_b]
        self.assertTrue(any(b.callback_data == f'cans:a:{r1["id"]}' for b in buttons))
        self.assertEqual(self.p1 in db.declined_people(self.sid), False)

    async def test_text_plus_and_da_confirm_single_pending_assignment(self):
        row = self._row(self.sound, self.p1)
        db.mark_asked(row['id'], '2027-01-01T10:00:00', 50)
        for word in ('+', 'да', 'смогу'):
            db.set_assignment_status(row['id'], 'pending')
            msg = SimpleNamespace(
                from_user=SimpleNamespace(id=101),
                text=word,
                answer=AsyncMock(return_value=SimpleNamespace(message_id=90)),
            )
            handled = await assignments.try_text_confirmation(msg)
            self.assertTrue(handled, word)
            self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')
            self.assertTrue(any('Записал' in a.args[0] for a in msg.answer.await_args_list))

    async def test_private_fallback_never_silently_ignores_regular_user(self):
        incoming = SimpleNamespace(
            from_user=SimpleNamespace(id=777, username='nobody', first_name='Чел'),
            text='привет',
            answer=AsyncMock(return_value=SimpleNamespace(message_id=91)),
        )
        with patch.object(config, 'ADMINS', set()):
            await common_handler.fallback(incoming)
        self.assertTrue(incoming.answer.await_count, 'fallback не должен молча игнорировать человека')

    async def test_send_poll_transient_network_error_keeps_poll_pending_for_retry(self):
        poll_id = db.create_poll(self.sid, self.sound, self.p2, kind='responsible')
        err = TelegramNetworkError(method=SimpleNamespace(), message='timeout')
        with patch.object(app.bot, 'send_message', new=AsyncMock(side_effect=err)):
            ok = await assignments.send_poll(poll_id)
        self.assertFalse(ok)
        poll = db.get_poll(poll_id)
        self.assertEqual(poll['status'], 'pending')
        self.assertIsNone(poll['message_id'])

        with patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=777))):
            self.assertTrue(await assignments.send_poll(poll_id))
        self.assertEqual(db.get_poll(poll_id)['message_id'], 777)

    async def test_click_on_closed_poll_says_closed_and_removes_buttons(self):
        poll_id = db.create_poll(self.sid, self.sound, self.p2, kind='responsible')
        db.set_poll_message(poll_id, 555)
        db.set_poll_status(poll_id, 'closed')
        cb = FakeCb(102, f'bq:{poll_id}:yes', message_id=555)
        await assignments.on_poll_answer(cb)

        self.assertIn('Опрос уже закрыт', cb.answers[-1][0])
        self.assertTrue(cb.message.edits[-1][1].get('reply_markup') is None)
        self.assertFalse(any(a['status'] == 'confirmed' and a['person_id'] == self.p2 for a in db.assignments_of(self.sid)))

    async def test_poll_yes_after_curator_replaced_slot_person_does_not_evict_new_person(self):
        row = self._row(self.sound, self.p1)
        db.set_skill(self.p3, self.sound, 'responsible')
        self.assertTrue(await assignments.offer_candidate(self.sid, self.sound, 'responsible', self.p2, assignment_id=row['id']))
        poll = db.polls_of_schedule(self.sid)[0]

        cb_change = FakeCb(900, f'cp:{self.iso}:{self.sound}:r:0:{self.p3}:{self.team}')
        await schedules_handler.apply_change_person(cb_change, SimpleNamespace(
            get_data=AsyncMock(return_value={'team_id': self.team}),
            clear=AsyncMock(), update_data=AsyncMock(), set_state=AsyncMock(),
        ))

        self.assertEqual(db.get_poll(poll['id'])['status'], 'closed')
        late = FakeCb(102, f'bq:{poll["id"]}:yes', message_id=poll['message_id'] or 99)
        await assignments.on_poll_answer(late)
        self.assertEqual(self.assignment_row()['person_id'], self.p3)

    def assignment_row(self):
        return next(a for a in db.assignments_of(self.sid) if a['role'] == self.sound and a['kind'] == 'responsible')

    async def _publish_minimal(self, row):
        with patch.object(assignments, 'notify_team', new=AsyncMock(return_value=1)):
            ok = await assignments.publish_schedule(self.sid)
        self.assertTrue(ok)
        return db.get_schedule_by_id(self.sid)['published_message_id']

    async def test_curator_confirm_button_confirms_person_without_dm(self):
        row = self._row(self.sound, self.p1)
        # Имитируем человека, закрывшего бота в ЛС: cb.answer всё равно срабатывает, статус confirmed
        cb = FakeCb(900, f'cok:{row["id"]}:{self.team}')
        with patch.object(app.bot, 'send_message', new=AsyncMock(side_effect=TelegramBadRequest(method=SimpleNamespace(), message='bot was blocked by the user'))):
            await schedules_handler.cb_curator_confirm(cb, SimpleNamespace(
                get_data=AsyncMock(return_value={'team_id': self.team}),
                clear=AsyncMock(), update_data=AsyncMock(), set_state=AsyncMock(),
            ))
        self.assertEqual(db.get_assignment(row['id'])['status'], 'confirmed')

    async def test_confirmed_slot_closes_competing_offers_for_same_slot(self):
        row = self._row(self.sound, self.p1)
        await assignments.offer_candidate(self.sid, self.sound, 'responsible', self.p2, assignment_id=row['id'])
        poll_id = db.polls_of_schedule(self.sid)[0]['id']

        db.place_person(self.sid, self.sound, 0, self.p3, 'confirmed')
        late = FakeCb(102, f'bq:{poll_id}:yes')
        await assignments.on_poll_answer(late)

        self.assertEqual(db.get_poll(poll_id)['status'], 'closed')
        self.assertEqual(self.assignment_row()['person_id'], self.p3)
    async def test_cb_remind_answers_once_before_network_and_edits_card(self):
        self._row(self.sound, self.p1)
        cb = FakeCb(900, f'rm:{self.iso}:{self.team}', events=self.events)
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={'team_id': self.team}),
            clear=AsyncMock(), update_data=AsyncMock(), set_state=AsyncMock(),
        )
        calls = []

        async def escalate(**kwargs):
            calls.append(('escalate', kwargs))
            return 2

        async def remind(sid):
            calls.append(('remind', sid))
            return 3

        with patch.object(schedules_handler, 'escalate_silent_assignments', side_effect=escalate), \
                patch.object(schedules_handler, 'run_reminders', side_effect=remind):
            await schedules_handler.cb_remind(cb, state)
        self.assertEqual([c[0] for c in calls], ['escalate', 'remind'])
        self.assertEqual(len(cb.answers), 1)
        self.assertEqual(cb.message.sent_texts, [])
        self.assertTrue(cb.message.edits)


class TraineeVsResponsibleNotifyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.role = db.add_role(self.team, '🎬', 'Режиссура', 1, key='directing')
        db.set_team_curator(self.team, 900)
        self.roma = db.add_person_by_tg_id(self.team, 104)
        db.rename(self.roma, 'Рома')
        db.set_skill(self.roma, self.role, 'trainee')
        self.angelika = db.add_person_by_tg_id(self.team, 105)
        db.rename(self.angelika, 'Анжелика')
        db.set_skill(self.angelika, self.role, 'responsible')
        self.iso = (local_now().date() + timedelta(days=4)).isoformat()
        self.sid = db.create_schedule(self.team, self.iso)
        db.set_schedule_status(self.sid, 'polling')

        self.sent = []

        async def fake_send(chat_id, text, **kwargs):
            self.sent.append((chat_id, text, kwargs))
            return SimpleNamespace(message_id=700 + len(self.sent))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=fake_send),
            patch.object(app.bot, 'edit_message_text', new=AsyncMock()),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()),
            patch.object(assignments, 'sending_allowed', return_value=True),
            patch.object(config, 'ADMINS', {900}),
        ]
        for p in self.patches:
            p.start()
        for name in ('answer_lock', '_question_lock', '_poll_lock', '_replacement_lock'):
            setattr(assignments, name, asyncio.Lock())

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    def _curator_texts(self):
        return [t for c, t, _ in self.sent if c == 900]

    async def test_trainee_confirm_is_marked_as_trainee_and_responsible_gap_is_explicit(self):
        db.put_assignment(self.sid, self.role, 0, self.angelika, 'pending', kind='responsible')
        db.put_assignment(self.sid, self.role, 0, self.roma, 'pending', kind='trainee')
        t_row = next(a for a in db.assignments_of(self.sid) if a['kind'] == 'trainee')

        await assignments.on_answer(FakeCb(104, f'ans:{t_row["id"]}:yes'))

        texts = self._curator_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn('стажёр', texts[0].lower())
        self.assertIn('Рома', texts[0])
        self.assertIn('Ответственный', texts[0])
        self.assertIn('не подтверждён', texts[0])
        self.assertNotIn('(ответственный)', texts[0])

    async def test_responsible_confirm_is_marked_as_responsible(self):
        db.put_assignment(self.sid, self.role, 0, self.angelika, 'pending', kind='responsible')
        r_row = next(a for a in db.assignments_of(self.sid) if a['kind'] == 'responsible')

        await assignments.on_answer(FakeCb(105, f'ans:{r_row["id"]}:yes'))

        texts = self._curator_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn('ответственный', texts[0].lower())
        self.assertIn('Анжелика', texts[0])
        self.assertNotIn('стаж', texts[0].lower())

    async def test_decline_after_trainee_confirmed_alert_names_responsible_slot_and_trainee(self):
        db.put_assignment(self.sid, self.role, 0, self.angelika, 'confirmed', kind='responsible')
        db.put_assignment(self.sid, self.role, 0, self.roma, 'confirmed', kind='trainee')
        r_row = next(a for a in db.assignments_of(self.sid) if a['kind'] == 'responsible')

        await assignments.on_answer(FakeCb(105, f'ans:{r_row["id"]}:no'))

        texts = self._curator_texts()
        self.assertTrue(any('Анжелика' in t and 'ответственн' in t.lower() for t in texts))
        alarms = [t for t in texts if t.startswith('🚨')]
        self.assertEqual(len(alarms), 1)
        self.assertIn('ответственного', alarms[0])
        self.assertIn('Рома', alarms[0])
        self.assertIn('стажёр', alarms[0].lower())
        # Стажёрский слот остаётся подтверждённым — поиск ответственного не трогает стажёра
        t_row = next(a for a in db.assignments_of(self.sid) if a['kind'] == 'trainee')
        self.assertEqual(t_row['person_id'], self.roma)
        self.assertEqual(t_row['status'], 'confirmed')

    async def test_trainee_decline_without_replacement_sends_no_red_alarm(self):
        db.put_assignment(self.sid, self.role, 0, self.roma, 'pending', kind='trainee')
        t_row = next(a for a in db.assignments_of(self.sid) if a['kind'] == 'trainee')

        await assignments.on_answer(FakeCb(104, f'ans:{t_row["id"]}:no'))

        texts = self._curator_texts()
        self.assertFalse(any(t.startswith('🚨') for t in texts))
        self.assertTrue(any('стажёр' in t.lower() and 'Рома' in t for t in texts))
        self.assertTrue(any('без стажёра' in t for t in texts))


if __name__ == '__main__':
    unittest.main()
