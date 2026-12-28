"""Тесты новых правил сервиса: приоритет, уборка, ближайшее служение, синхронизация, БД и UX."""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.state import State

import app
import auto
import assignments
import config
import db
import keyboards as kb
import scheduler
from assignments import handle_schedule_callback, sync_published_schedule, sync_service_sheet
from handlers import common as common_handler
from handlers import people as people_handler
from handlers import schedules as schedules_handler
from notifications import local_now
from fakes import FakeCallback, FakeMessage, FakeState


def publish_service(team_id, iso):
    sid = db.create_schedule(team_id, iso)
    db.set_schedule_status(sid, 'published')
    return sid


class DbPathTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.p.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.camera = db.add_role(self.team, '📹', 'Камера', 1, key='camera')

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()


class PriorityAndCleaningTests(DbPathTestCase):
    def test_priority_penalizes_consecutive_streak_and_prefers_long_rest(self):
        t = self.team
        a = db.add_person(t, 'Служит часто', None, [(self.sound, 'responsible')])
        b = db.add_person(t, 'Давно не служил', None, [(self.sound, 'responsible')])
        c = db.add_person(t, 'Отдыхал одну', None, [(self.sound, 'responsible')])
        db.update_role(t, self.sound, slots=2)
        base = date.fromisoformat('2027-02-07')
        s1 = publish_service(t, (base - timedelta(days=14)).isoformat())
        db.put_assignment(s1, self.sound, 0, a, 'confirmed')
        db.put_assignment(s1, self.sound, 1, c, 'confirmed')
        s2 = publish_service(t, (base - timedelta(days=7)).isoformat())
        db.put_assignment(s2, self.sound, 0, a, 'confirmed')

        ranked_ids = [p['id'] for p in scheduler.rank_candidates(t, self.sound, base.isoformat(), busy=set())]
        self.assertEqual(ranked_ids, [b, c, a])
        self.assertEqual(db.service_streaks(t, base.isoformat())[a], 2)

    def test_future_signals_do_not_leak_and_signals_dedup(self):
        t = self.team
        p = db.add_person(t, 'Человек', None, [(self.sound, 'responsible')])
        future = (date.fromisoformat('2027-05-01') + timedelta(days=10)).isoformat()
        db.add_signal('manual_add', p, self.sound, future)
        self.assertEqual(scheduler.learned_scores(t, self.sound, '2027-05-01').get(p, 0.0), 0.0)

        for _ in range(4):
            db.add_signal('decline', p, self.sound, '2027-05-01')
        rows = [s for s in db.signals_for_role(t, self.sound) if s['person_id'] == p and s['date'] == '2027-05-01']
        self.assertEqual(len(rows), 1)
        db.add_signal('confirm', p, self.sound, '2027-05-01')
        rows_after = [s for s in db.signals_for_role(t, self.sound) if s['person_id'] == p and s['date'] == '2027-05-01']
        self.assertEqual(len(rows_after), 1)
        self.assertEqual(rows_after[0]['kind'], 'confirm')

    def test_combine_role_priority_uses_role_gaps(self):
        t = self.team
        clean_key = db.add_role(t, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(t, clean_key)
        long_ago = db.add_person(t, 'Давно помогал', None, [])
        recent = db.add_person(t, 'Недавно помогал', None, [])
        never_1 = db.add_person(t, 'Ни разу 1', None, [])
        never_2 = db.add_person(t, 'Ни разу 2', None, [])
        base = date.fromisoformat('2027-03-07')
        target = (base + timedelta(days=7)).isoformat()
        d1 = publish_service(t, '2027-02-28')
        db.put_assignment(d1, clean_key, 0, long_ago, 'confirmed')
        d2 = publish_service(t, base.isoformat())
        db.put_assignment(d2, clean_key, 0, recent, 'confirmed')
        publish_service(t, (base + timedelta(days=1)).isoformat())
        self.assertEqual(db.role_gaps(t, clean_key, target)[never_1], 3)
        self.assertEqual(db.role_gaps(t, clean_key, target)[long_ago], 2)
        self.assertEqual(db.role_gaps(t, clean_key, target)[recent], 1)
        ranked = [p['id'] for p in scheduler.rank_candidates(t, clean_key, target, busy=set())]
        self.assertLess(ranked.index(never_1), ranked.index(long_ago))
        self.assertLess(ranked.index(long_ago), ranked.index(recent))
        self.assertTrue(long_ago and never_2)

    def test_combine_role_does_not_reset_main_gap_or_conflict(self):
        t = self.team
        clean_key = db.add_role(t, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(t, clean_key)
        p = db.add_person(t, 'Только в доп. роли', None, [(self.sound, 'responsible')])
        publish_service(t, '2027-02-07')
        sid_clean = publish_service(t, '2027-02-14')
        db.put_assignment(sid_clean, clean_key, 0, p, 'confirmed', kind='responsible')
        gaps = db.service_gaps(t, '2027-02-28')
        self.assertEqual(gaps[p], 2)
        self.assertEqual(db.role_gaps(t, clean_key, '2027-02-28')[p], 0)
        self.assertEqual(db.service_streaks(t, '2027-02-28').get(p, 0), 0)

    def test_combine_assignment_never_conflicts_and_survives_main_confirm(self):
        t = self.team
        clean_key = db.add_role(t, '🧺', 'Поддержка', 1, key='support')
        db.toggle_role_combine(t, clean_key)
        p = db.add_person(t, 'Иван', None, [(self.sound, 'responsible')])
        iso = (date.today() + timedelta(days=5)).isoformat()
        sid = db.create_schedule(t, iso)
        db.put_assignment(sid, clean_key, 0, p, 'confirmed')
        db.put_assignment(sid, self.sound, 0, p, 'pending')
        row_cleaning = next(a for a in db.assignments_of(sid) if a['role'] == clean_key)
        row_media = next(a for a in db.assignments_of(sid) if a['role'] == self.sound)
        self.assertIsNone(assignments.busy_conflict(db.get_schedule_by_id(sid), self.sound, p))
        self.assertIsNone(assignments.busy_conflict(db.get_schedule_by_id(sid), clean_key, p, except_id=row_cleaning['id']))
        assignments._clear_provisional(db.get_schedule_by_id(sid), p, row_media['id'])
        self.assertEqual(db.get_assignment(row_cleaning['id'])['status'], 'confirmed')


class ServiceFlowAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.p.start()
        db.init()
        self.team = db.create_team('Медиа')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        self.camera = db.add_role(self.team, '📹', 'Камера', 1, key='camera')
        self.a = db.add_person(self.team, 'Аня', 'anya', [(self.sound, 'responsible')])
        self.b = db.add_person(self.team, 'Боря', 'borya', [(self.sound, 'responsible')])
        with db.conn() as c:
            c.execute("UPDATE people SET tg_id = 501 WHERE id = ?", (self.a,))
            c.execute("UPDATE people SET tg_id = 502 WHERE id = ?", (self.b,))
        self.iso = (local_now().date() + timedelta(days=2)).isoformat()
        db.set_main_service_day(self.team, date.fromisoformat(self.iso).weekday())
        db.set_setting(self.team, 'lead_days', '10')
        db.set_setting(self.team, 'publish_hours', '24')
        db.set_setting(self.team, 'publish_chat', '-1001')
        self.sent = []
        self.edits = []

        async def send(chat_id, text, **kw):
            self.sent.append((str(chat_id), text, kw))
            return SimpleNamespace(message_id=1000 + len(self.sent))

        async def edit(text, chat_id, message_id, **kw):
            self.edits.append((str(chat_id), message_id, text, kw))

        self.patches = [
            patch.object(app.bot, 'send_message', side_effect=send),
            patch.object(app.bot, 'edit_message_text', side_effect=edit),
            patch.object(app.bot, 'delete_message', new=AsyncMock()),
            patch.object(app.bot, 'edit_message_reply_markup', new=AsyncMock()),
            patch('assignments.sending_allowed', return_value=True),
            patch('auto.sending_allowed', return_value=True),
            patch.object(config, 'ADMINS', {900}),
        ]
        for p in self.patches:
            p.start()
        for name in ('answer_lock', '_question_lock', '_poll_lock', '_reminder_lock', '_send_poll_lock', '_publish_lock'):
            setattr(assignments, name, asyncio.Lock())

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.p.stop()
        self.tmp.cleanup()

    async def test_autopilot_only_nearest_and_future_bookings_untouched_even_when_flag_off(self):
        future_far = (date.fromisoformat(self.iso) + timedelta(days=14)).isoformat()
        far_sid = db.create_schedule(self.team, future_far)
        db.put_assignment(far_sid, self.sound, 0, self.a, 'confirmed', reserved=True)
        db.set_schedule_status(far_sid, 'reserved')
        db.set_setting(self.team, 'auto_enabled', '0')

        await auto.create_due_schedules(self.team)
        near_sid = db.get_schedule(self.team, self.iso)['id']
        self.assertEqual(db.get_schedule_by_id(near_sid)['status'], 'published')
        far_rows = db.assignments_of(far_sid)
        self.assertEqual(len(far_rows), 1)
        self.assertEqual(far_rows[0]['status'], 'confirmed')
        self.assertEqual(far_rows[0]['person_id'], self.a)
        self.assertTrue(far_rows[0]['reserved'])
        self.assertEqual(db.get_schedule_by_id(far_sid)['status'], 'reserved')

        db.put_assignment(near_sid, self.camera, 0, self.b, 'confirmed', reserved=True, kind='responsible')
        scheduler.build_draft(self.team, self.iso, keep_confirmed=True)
        booked = next(a for a in db.assignments_of(near_sid) if a['role'] == self.camera)
        self.assertEqual(booked['person_id'], self.b)
        self.assertTrue(booked['reserved'])

    async def test_publish_due_never_publishes_already_started_service(self):
        sid = scheduler.build_draft(self.team, self.iso)
        with patch.object(auto.scheduler, 'service_started', return_value=True):
            self.assertEqual(await auto.publish_due(self.team), [])
        self.assertNotEqual(db.get_schedule_by_id(sid)['status'], 'published')

    async def test_monthly_reports_isolated_and_marks_only_delivered(self):
        t2 = db.create_team('Вторая')
        real_stats = db.monthly_stats
        today_d1 = local_now().date().replace(day=1)

        def flaky_stats(team_id, first, last):
            if team_id == self.team:
                raise RuntimeError('db fail team1')
            return real_stats(team_id, first, last)

        with patch.object(db, 'monthly_stats', side_effect=flaky_stats), \
                patch.object(auto, 'notify_team', new=AsyncMock(return_value=1)):
            sent = await auto.monthly_reports(today_d1)
            self.assertIn(t2, sent)
            self.assertNotIn(self.team, sent)

        stats = {'schedules': 2, 'served': [], 'declined': [], 'vacant': 0, 'unserved': []}
        with patch.object(db, 'monthly_stats', return_value=stats), \
                patch.object(auto, 'notify_team', new=AsyncMock(return_value=0)):
            self.assertEqual(await auto.monthly_reports(today_d1), [])
        with patch.object(db, 'monthly_stats', return_value=stats), \
                patch.object(auto, 'notify_team', new=AsyncMock(return_value=1)):
            sent_ok = await auto.monthly_reports(today_d1)
            self.assertIn(self.team, sent_ok)

    async def test_sync_edits_all_registered_posts_in_place_and_never_creates_on_delete_error(self):
        db.set_skill(self.b, self.camera, 'responsible')
        sid = scheduler.build_draft(self.team, self.iso)
        self.assertTrue(await assignments.publish_schedule(sid))
        db.add_published_post(sid, 'max', 'max_chat_1', 'mid_max_1')
        self.edits.clear()
        self.sent.clear()

        fake_client = SimpleNamespace(edit_message=AsyncMock(return_value={'success': True}), send=AsyncMock())
        with patch('assignments._max_client', return_value=fake_client):
            db.set_schedule_description(sid, 'Детали служения')
            self.assertTrue(await sync_published_schedule(sid))
            self.assertTrue(any(cid == '-1001' for cid, _, _, _ in self.edits))
            fake_client.edit_message.assert_awaited_once()
            self.assertEqual(fake_client.edit_message.await_args.args[0], 'mid_max_1')
            fake_client.send.assert_not_awaited()

            self.sent.clear()
            err = TelegramBadRequest(method=SimpleNamespace(), message='Bad Request: message to edit not found')
            with patch.object(app.bot, 'edit_message_text', new=AsyncMock(side_effect=err)):
                db.set_schedule_description(sid, 'Ещё правка')
                self.assertFalse(await sync_published_schedule(sid))
                await sync_published_schedule(sid)
            tg_sends = [c for c, _, _ in self.sent if c == '-1001']
            self.assertEqual(tg_sends, [])
            warn_msgs = [t for c, t, _ in self.sent if 'не создаю дубль' in t]
            self.assertEqual(len(warn_msgs), 1)

    async def test_published_schedule_without_registered_post_is_never_created_again(self):
        for offset, action in enumerate((sync_published_schedule, assignments.publish_schedule), start=1):
            iso = (date.fromisoformat(self.iso) + timedelta(days=offset)).isoformat()
            sid = publish_service(self.team, iso)
            db.put_assignment(sid, self.sound, 0, self.a, 'confirmed')
            self.sent.clear()

            await action(sid)

            self.assertFalse(any(chat_id == '-1001' for chat_id, _, _ in self.sent))
            self.assertEqual(db.published_posts(sid), [])

    async def test_schedule_is_not_published_to_max_mirror_channel(self):
        db.set_skill(self.b, self.camera, 'responsible')
        db.set_app_setting('max_channel_id', 'max-mirror-chan')
        sid = scheduler.build_draft(self.team, self.iso)

        fake_client = SimpleNamespace(
            edit_message=AsyncMock(return_value={'success': True}),
            send=AsyncMock(return_value={'message': {'body': {'mid': 'mx-1'}}}),
        )
        with patch.object(assignments, 'MAX_BOT_TOKEN', 'tok'), \
                patch('assignments._max_client', return_value=fake_client):
            self.assertTrue(await assignments.publish_schedule(sid))

        fake_client.send.assert_not_awaited()
        self.assertEqual([p['platform'] for p in db.published_posts(sid)], ['tg'])
        self.assertFalse(any(c == 'max-mirror-chan' for c, _, _ in self.sent))
        self.assertTrue(any(c == '-1001' and 'РАСПИСАНИЕ' in t for c, t, _ in self.sent))

        self.sent.clear()
        db.set_setting(self.team, 'publish_chat', '')
        sid2 = scheduler.build_draft(self.team, (date.fromisoformat(self.iso) + timedelta(days=7)).isoformat())
        with patch.object(assignments, 'MAX_BOT_TOKEN', 'tok'), \
                patch('assignments._max_client', return_value=fake_client):
            self.assertFalse(await assignments.publish_schedule(sid2))

        fake_client.send.assert_not_awaited()
        self.assertEqual(db.published_posts(sid2), [])
        self.assertTrue(any('Чат публикации не настроен' in t for _, t, _ in self.sent))

    async def test_sheet_is_single_message_and_edited_in_place_on_changes(self):
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.a, 'pending')
        cb = FakeCallback(900, f'sh:{self.iso}:{self.team}')
        await schedules_handler.open_sheet(cb, self.team, self.iso)
        s_row = db.get_schedule_by_id(sid)
        self.assertIsNotNone(s_row['sheet_message_id'])
        sheet_mid = s_row['sheet_message_id']
        sheet_sends_first = [m for m in self.sent if 'Лист расписания' in m[1]]
        self.assertEqual(len(sheet_sends_first), 1)

        self.sent.clear()
        self.edits.clear()
        db.set_assignment_status(db.assignments_of(sid)[0]['id'], 'confirmed')
        self.assertTrue(await sync_service_sheet(sid))
        edited_sheet = [e for e in self.edits if e[1] == sheet_mid]
        self.assertTrue(edited_sheet)
        self.assertIn('Аня', edited_sheet[0][2])
        self.assertEqual(self.sent, [], 'при фоновом обновлении листа новых сообщений быть не должно')

    async def test_post_button_volunteer_works_when_dm_blocked(self):
        db.delete_role(self.team, self.camera)
        db.update_role(self.team, self.sound, slots=2)
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.a, 'confirmed')
        db.save_publication(sid, '-1001', 777, '{}')
        db.update_published_snapshot(sid, '{}')

        with patch.object(app.bot, 'send_message', new=AsyncMock(side_effect=TelegramForbiddenError(method=SimpleNamespace(), message='blocked'))):
            reply = await handle_schedule_callback('join', sid, platform='tg', tg_id=502, username='borya', full_name='Боря')
        self.assertIn('✅', reply)
        b_rows = [r for r in db.assignments_of(sid) if r['person_id'] == self.b and r['kind'] != 'clean']
        self.assertTrue(b_rows and b_rows[0]['status'] == 'confirmed')
        self.assertTrue(any(cid == '-1001' and mid == 777 for cid, mid, _, _ in self.edits), 'пост обновлён правкой существующего сообщения 777')
        self.assertFalse(any(c == '-1001' for c, _, _ in self.sent), 'новый пост вместо старого не создан')

    async def test_post_button_adopts_nick_row_and_matches_max_only_by_max_user_id(self):
            clean_key = db.add_role(self.team, '🧺', 'Поддержка', 1, key='support')
            db.toggle_role_combine(self.team, clean_key)
            nick_pid = db.add_person(self.team, 'Коля Ник', 'kolyanick', [(self.camera, 'responsible')])
            self.assertIsNone(db.get_person(nick_pid)['tg_id'])
            sid = scheduler.build_draft(self.team, self.iso)
            db.set_schedule_status(sid, 'published')
            reply = await handle_schedule_callback('join', sid, platform='tg', tg_id=777777, username='kolyanick', full_name='Коля')
            p_after = db.get_person(nick_pid)
            self.assertEqual(p_after['tg_id'], 777777)
            self.assertIn('Записал', reply)

            for row in db.assignments_of(sid):
                if row['role'] == clean_key:
                    db.vacate_assignment(row['id'])
            spoof_reply = await handle_schedule_callback(
                'clean', sid, platform='max', username='kolyanick', full_name='Коля Ник', max_user_id='max-stranger'
            )
            self.assertIn('✅', spoof_reply)
            spoof_person = db.get_person_by_max_user_id('max-stranger')
            self.assertIsNotNone(spoof_person)
            self.assertNotEqual(spoof_person['id'], nick_pid)
            self.assertFalse([r for r in db.assignments_of(sid) if r['role'] == clean_key and r['person_id'] == nick_pid])

            for row in db.assignments_of(sid):
                if row['role'] == clean_key:
                    db.vacate_assignment(row['id'])
            self.assertTrue(db.set_person_max_user_id(nick_pid, 'max-kolya'))
            clean_reply = await handle_schedule_callback(
                'clean', sid, platform='max', username='other', full_name='Чужое Имя', max_user_id='max-kolya'
            )
            self.assertIn('✅', clean_reply)
            self.assertEqual(db.get_person(nick_pid)['tg_id'], 777777)
            combine_rows = [r for r in db.assignments_of(sid) if r['role'] == clean_key and r['person_id'] == nick_pid]
            self.assertTrue(combine_rows and combine_rows[0]['status'] == 'confirmed' and combine_rows[0]['kind'] == 'responsible')


    async def test_minimal_main_screen_and_fsm_safety(self):
        markup = kb.team_card(self.team)
        texts = [b.text for row in markup.inline_keyboard for b in row]
        self.assertEqual(texts[:3], ['📅 Расписание', '👥 Команда', '⚙️ Настройки'])
        self.assertLessEqual(len(texts), 4)

        state = FakeState({'team_id': self.team, 'form': 'x'}, state=State())
        msg = FakeMessage(999, text='/start')
        await common_handler.cmd_start(msg, state)
        self.assertIsNone(state.state)
        self.assertEqual(state.data, {})

        handler_obj = next(
            h for h in people_handler.router.message.handlers
            if h.callback.__name__ == 'on_add_input'
        )
        lambdas = [
            f.callback for f in handler_obj.filters
            if getattr(f.callback, '__name__', '') == '<lambda>'
        ]
        self.assertTrue(lambdas)
        for fn in lambdas:
            self.assertFalse(fn(SimpleNamespace(text='/maxpost')))
            self.assertTrue(fn(SimpleNamespace(text='@ivan')))

    async def test_curator_combine_candidates_include_people_busy_on_main_roles(self):
            t = self.team
            clean_key = db.add_role(t, '🧺', 'Поддержка', 1, key='support')
            db.toggle_role_combine(t, clean_key)
            sid = db.create_schedule(t, self.iso)
            cleaning_sid = sid
            db.put_assignment(sid, self.sound, 0, self.a, 'confirmed')

            cand = scheduler.manual_candidates(t, clean_key, 'responsible', self.iso, cleaning_sid, 0)
            cand_ids = {p['id'] for p, _ in cand}
            self.assertIn(self.a, cand_ids, 'основной состав доступен для совмещаемой роли')
            placed = db.place_person(cleaning_sid, clean_key, 0, self.a, 'pending')
            self.assertEqual(db.get_assignment(placed['id'])['person_id'], self.a)



class DatabaseIntegrityTests(DbPathTestCase):
    def test_link_person_never_overwrites_other_tg_and_merges_without_fk_error(self):
        t = self.team
        p_owner = db.add_person(t, 'Владелец', 'owner_nick', [(self.sound, 'responsible')])
        with db.conn() as c:
            c.execute("UPDATE people SET tg_id = 555 WHERE id = ?", (p_owner,))

        res = db.link_person(888, 'owner_nick', 'Чужой')
        self.assertTrue(res is None or res['id'] != p_owner)
        self.assertEqual(db.get_person(p_owner)['tg_id'], 555)

        p_nick = db.add_person(t, 'Пётр', 'petr', [(self.camera, 'responsible')])
        p_stub = db.upsert_passive_person(t, 777, None, 'id 777')
        p_stub = db.get_person_by_tg_id(777)
        iso = (date.today() + timedelta(days=3)).isoformat()
        sid = db.create_schedule(t, iso)
        db.put_assignment(sid, self.sound, 0, p_stub['id'], 'pending')

        linked = db.link_person(777, 'petr', 'Пётр')
        self.assertIsNotNone(linked)
        linked_id = linked['id']
        self.assertEqual(linked_id, p_stub['id'])
        self.assertEqual(db.get_person(linked_id)['tg_id'], 777)
        self.assertEqual(db.skill_level(linked_id, self.camera), 'responsible')
        self.assertIsNone(db.get_person(p_nick))
        ass = db.assignments_of(sid)
        self.assertTrue(any(a['person_id'] == linked_id for a in ass))
        with db.conn() as c:
            fk_errors = c.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(fk_errors, [])

    def test_migration_with_two_trainee_skills_succeeds_and_dedups(self):
        p = db.add_person(self.team, 'Два стажёра', None, [(self.sound, 'trainee')])
        with db.conn() as c:
            c.execute("DROP INDEX IF EXISTS idx_one_trainee_role")
            c.execute("INSERT OR REPLACE INTO skills (person_id, role, mastery) VALUES (?, ?, 'trainee')", (p, self.camera))
        db.init()
        trainees = [s for s in db.skills_of(p) if s['mastery'] == 'trainee']
        self.assertEqual(len(trainees), 1)
        db.init()

    def test_deleted_roles_do_not_resurrect_and_new_team_has_no_preset_roles(self):
            self.assertEqual(db.roles_for_team(db.create_team('Пустая')), [])
            worship = db.add_role(self.team, '🎤', 'Прославление', 1, key='worship')
            clean_key = db.add_role(self.team, '🧹', 'Уборка', 2, key='clean')
            db.delete_role(self.team, worship)
            db.delete_role(self.team, clean_key)
            db.init()
            self.assertIsNone(db.role_by_key(self.team, worship))
            self.assertIsNone(db.role_by_key(self.team, clean_key))


    def test_delete_role_cleans_skills_and_future_assignments_and_returns_ids(self):
        t = self.team
        pid = db.add_person(t, 'Иван', None, [(self.camera, 'responsible')])
        iso = (date.today() + timedelta(days=5)).isoformat()
        sid = db.create_schedule(t, iso)
        db.put_assignment(sid, self.camera, 0, pid, 'pending')
        db.create_poll(sid, self.camera, pid, kind='responsible')

        affected = db.delete_role(t, self.camera)
        self.assertIn(sid, affected)
        self.assertIsNone(db.skill_level(pid, self.camera))
        self.assertEqual(db.assignments_of(sid), [])
        self.assertEqual(db.polls_of_schedule(sid), [])

    def test_delete_person_clears_reserved_flag_and_group_unique_transfer(self):
        pid = db.add_person(self.team, 'Бронь', None, [])
        iso = (date.today() + timedelta(days=5)).isoformat()
        sid = db.create_schedule(self.team, iso)
        db.put_assignment(sid, self.sound, 0, pid, 'pending', reserved=True)
        db.delete_person(pid)
        row = db.assignments_of(sid)[0]
        self.assertEqual(row['status'], 'vacant')
        self.assertEqual(row['reserved'], 0)

        t2 = db.create_team('Другая')
        db.set_team_group(self.team, -100500, 'Группа')
        with self.assertRaises(ValueError):
            db.set_team_group(t2, -100500, 'Группа')
        self.assertEqual(db.get_team(self.team)['group_chat_id'], -100500)
        self.assertIsNone(db.get_team(t2)['group_chat_id'])
        self.assertEqual(db.team_by_group(-100500)['id'], self.team)

    def test_build_draft_keeps_asked_pending_ids(self):
        t = self.team
        lead = db.add_person(t, 'Лид', None, [(self.sound, 'responsible')])
        tr = db.add_person(t, 'Стажёр', None, [])
        db.set_skill(tr, self.sound, 'trainee')
        iso = (date.today() + timedelta(days=4)).isoformat()
        sid = db.create_schedule(t, iso)
        db.put_assignment(sid, self.sound, 0, lead, 'pending')
        db.put_assignment(sid, self.sound, 0, tr, 'pending', kind='trainee')
        tr_row = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        db.mark_asked(tr_row['id'], '2027-01-01T10:00:00', 444)

        scheduler.build_draft(t, iso, keep_confirmed=True)
        tr_after = next(a for a in db.assignments_of(sid) if a['kind'] == 'trainee')
        self.assertEqual(tr_after['id'], tr_row['id'])
        self.assertEqual(tr_after['person_id'], tr)
        self.assertEqual(tr_after['asked_at'], '2027-01-01T10:00:00')


if __name__ == '__main__':
    unittest.main()
