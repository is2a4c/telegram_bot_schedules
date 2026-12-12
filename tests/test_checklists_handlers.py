import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ['BOT_TOKEN'] = '123456:TEST_TOKEN'

import app
import db
from handlers import checklists as cl_handler
from fakes import FakeCallback, FakeMessage, FakeState


class ChecklistHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(db, 'DB_PATH', str(Path(self.tmp.name) / 'test.db'))
        self.path_patch.start()
        db.init()
        self.team = db.create_team('Тест')
        self.sound = db.add_role(self.team, '🎧', 'Звук', 1, key='sound')
        db.set_team_curator(self.team, 900)
        self.weekday = date.today().weekday()
        db.set_setting(self.team, 'service_days', str(self.weekday))
        db.set_service_start(self.team, self.weekday, '10:00')
        self.iso = (date.today() + timedelta(days=3)).isoformat()
        self.lead = db.add_person(self.team, 'Аня', None, [('sound', 'responsible')])
        self.patches = [
            patch.object(app.bot, 'send_message', new=AsyncMock(return_value=SimpleNamespace(message_id=10))),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_checklist_menu_and_create_via_forms(self):
        cb = FakeCallback(900, f'cl:{self.team}')
        await cl_handler.cb_checklists(cb, FakeState())
        self.assertTrue(cb.message.edit_text.await_count == 1)

        scope_cb = FakeCallback(900, f'cl:{self.team}:new')
        await cl_handler.cb_checklists(scope_cb, FakeState())
        self.assertIn('Выбери, к чему', scope_cb.message.edit_text.await_args.args[0])

        state = FakeState()
        await cl_handler.cb_checklists(FakeCallback(900, f'cl:{self.team}:new:{self.sound}'), state)
        empty = FakeMessage(900, text=' ')
        await cl_handler.on_checklist_title(empty, state)
        self.assertIn('Пусто', empty.answers[-1][0])

        title = FakeMessage(900, text='Проверка звука')
        await cl_handler.on_checklist_title(title, state)
        checklist = db.checklists_for_team(self.team)[0]
        self.assertEqual(checklist['title'], 'Проверка звука')
        self.assertIsNone(state.state)

    async def test_items_add_edit_reorder_and_delete(self):
        cid = db.add_checklist(self.team, self.sound, 'Звук')
        state = FakeState()
        await cl_handler.cb_checklists(FakeCallback(900, f'cl:{self.team}:itemadd:{cid}:{self.iso}:0'), state)
        msg = FakeMessage(900, text='Проверить пульт\nНастроить монитор')
        await cl_handler.on_checklist_item(msg, state)
        items = db.checklist_state(cid, None)
        self.assertEqual([i['text'] for i in items], ['Проверить пульт', 'Настроить монитор'])

        down = FakeCallback(900, f'cl:{self.team}:itemdown:{cid}:{items[0]["id"]}:{self.iso}:0')
        await cl_handler.cb_checklists(down, FakeState())
        self.assertEqual(db.checklist_state(cid, None)[0]['text'], 'Настроить монитор')

        edit_state = FakeState()
        await cl_handler.cb_checklists(FakeCallback(900, f'cl:{self.team}:itemedit:{cid}:{items[1]["id"]}:{self.iso}:0'), edit_state)
        edit_msg = FakeMessage(900, text='Проверить микрофоны')
        await cl_handler.on_checklist_item_edit(edit_msg, edit_state)
        self.assertEqual(db.checklist_state(cid, None)[0]['text'], 'Проверить микрофоны')

        confirm = FakeCallback(900, f'cl:{self.team}:itemdel:{cid}:{items[1]["id"]}:{self.iso}:0')
        await cl_handler.cb_checklists(confirm, FakeState())
        self.assertIn('Удалить пункт', confirm.message.edit_text.await_args.args[0])

        yes = FakeCallback(900, f'cl:{self.team}:itemdel_yes:{cid}:{items[1]["id"]}:{self.iso}:0')
        await cl_handler.cb_checklists(yes, FakeState())
        self.assertTrue(db.get_checklist_item(items[1]['id'])['archived'])

    async def test_rule_fixed_time_before_and_days(self):
        cid = db.add_checklist(self.team, self.sound, 'Звук')
        state = FakeState()
        await cl_handler.cb_checklists(FakeCallback(900, f'cl:{self.team}:time_fixed:{cid}:{self.iso}'), state)
        out_of_window = FakeMessage(900, text='23:00')
        await cl_handler.on_checklist_time(out_of_window, state)
        self.assertIn('Можно с 09:00', out_of_window.answers[-1][0])

        valid = FakeMessage(900, text='09:30')
        await cl_handler.on_checklist_time(valid, state)
        self.assertEqual(db.get_checklist(cid)['send_time'], '09:30')

        before_state = FakeState()
        await cl_handler.cb_checklists(FakeCallback(900, f'cl:{self.team}:time_before:{cid}:{self.iso}'), before_state)
        early = FakeMessage(900, text='700')
        await cl_handler.on_checklist_before(early, before_state)
        self.assertIn('Уменьши число минут', early.answers[-1][0])

        good = FakeMessage(900, text='60')
        await cl_handler.on_checklist_before(good, before_state)
        self.assertEqual(db.get_checklist(cid)['send_before'], 60)

        db.set_checklist_weekdays(cid, {self.weekday})
        toggle = FakeCallback(900, f'cl:{self.team}:daytoggle:{cid}:{self.iso}:{self.weekday}')
        await cl_handler.cb_checklists(toggle, FakeState())
        self.assertTrue(toggle.answers[-1][1])

        all_days = FakeCallback(900, f'cl:{self.team}:daysall:{cid}:{self.iso}')
        await cl_handler.cb_checklists(all_days, FakeState())
        self.assertEqual(db.checklist_weekdays(db.get_checklist(cid)), set(range(7)))

        off = FakeCallback(900, f'cl:{self.team}:time_off:{cid}:{self.iso}')
        await cl_handler.cb_checklists(off, FakeState())
        self.assertIsNone(db.get_checklist(cid)['send_before'])

    async def test_show_mark_sendnow_copy_and_delete(self):
        cid = db.add_checklist(self.team, self.sound, 'Звук')
        item_id = db.add_checklist_item(cid, 'Проверить')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, self.lead, 'confirmed')
        self.assertEqual(db.get_person_by_tg_id(700), None)

        show = FakeCallback(900, f'cl:{self.team}:show:{cid}:{self.iso}')
        await cl_handler.cb_checklists(show, FakeState())
        self.assertTrue(show.message.edit_text.await_count == 1)

        mark = FakeCallback(900, f'cl:{self.team}:mark:{cid}:{self.iso}:{item_id}:0:0')
        await cl_handler.cb_checklists(mark, FakeState())
        self.assertEqual(mark.answers[-1][0], '✅ Проверено')
        self.assertEqual(db.checklist_state(cid, sid)[0]['status'], 'ok')

        sendnow = FakeCallback(900, f'cl:{self.team}:sendnow:{cid}:{self.iso}')
        with patch.object(cl_handler, 'send_checklist_now', new=AsyncMock(return_value=(1, 0))):
            await cl_handler.cb_checklists(sendnow, FakeState())
        self.assertIn('Отправлено: 1', sendnow.answers[-1][0])

        copy_menu = FakeCallback(900, f'cl:{self.team}:copy:{cid}')
        await cl_handler.cb_checklists(copy_menu, FakeState())
        copy_to = FakeCallback(900, f'cl:{self.team}:copyto:{cid}:-')
        await cl_handler.cb_checklists(copy_to, FakeState())
        self.assertEqual(len(db.checklists_for_team(self.team)), 2)

        del_confirm = FakeCallback(900, f'cl:{self.team}:del:{cid}')
        await cl_handler.cb_checklists(del_confirm, FakeState())
        del_yes = FakeCallback(900, f'cl:{self.team}:del:{cid}:yes')
        await cl_handler.cb_checklists(del_yes, FakeState())
        self.assertIsNone(db.get_checklist(cid))

    async def test_assignment_checklists_requires_owner(self):
        db.add_checklist(self.team, self.sound, 'Звук')
        participant = db.add_person_by_tg_id(self.team, 700)
        db.set_skill(participant, self.sound, 'responsible')
        sid = db.create_schedule(self.team, self.iso)
        db.put_assignment(sid, self.sound, 0, participant, 'pending')
        aid = db.assignments_of(sid)[0]['id']

        foreign = FakeCallback(999, f'clr:{aid}')
        await cl_handler.cb_assignment_checklists(foreign)
        self.assertEqual(foreign.answers[-1][0], 'Это не твоё служение')

        owner = FakeCallback(700, f'clr:{aid}')
        await cl_handler.cb_assignment_checklists(owner)
        self.assertTrue(any('Чек-листы' in text for text, _ in owner.message.answers))

    async def test_mark_past_date_denied_for_participant(self):
        cid = db.add_checklist(self.team, self.sound, 'Звук')
        item_id = db.add_checklist_item(cid, 'Проверить')
        past = (date.today() - timedelta(days=2)).isoformat()
        sid = db.create_schedule(self.team, past)
        db.put_assignment(sid, self.sound, 0, self.lead, 'confirmed')

        mark = FakeCallback(700, f'cl:{self.team}:mark:{cid}:{past}:{item_id}:0:0')
        await cl_handler.cb_checklists(mark, FakeState())
        self.assertEqual(mark.answers[-1], ('Прошлая дата — только просмотр', True))


if __name__ == '__main__':
    unittest.main()
