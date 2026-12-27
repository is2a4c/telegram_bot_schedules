"""Проверки конфигурации, скриптов загрузки, бэкапов, systemd, Docker и деплоя."""
import errno
import gzip
import importlib
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import db  # noqa: E402
import import_history  # noqa: E402
import seed  # noqa: E402


def load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_quiet(func, *args, **kwargs):
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        return func(*args, **kwargs)


backup_mod = load_module("infra_backup_mod", "deploy/backup.py")
telegram_ip = load_module("infra_telegram_ip", "deploy/telegram_ip.py")
watchdog = load_module("infra_watchdog", "deploy/watchdog.py")

OLD_NICKS = [
    "anji_bannova", "DDD76WWW", "bannov_danil", "Lonely_Rivers", "lew48",
    "Eldrasil", "Zxsfrog", "artkoz", "bot4e", "is2a4c", "Vladislove48",
]


class ConfigTests(unittest.TestCase):
    def reload_with(self, env: dict[str, str]):
        with patch.dict(os.environ, env, clear=True):
            return importlib.reload(config)

    def tearDown(self):
        with patch.dict(os.environ, {}, clear=True):
            importlib.reload(config)

    def test_required_exports_kept_and_default_roles_unchanged(self):
        names = [
            "BOT_TOKEN", "ADMINS", "PUBLISH_CHAT_ID", "MAX_BOT_TOKEN", "MAX_CHANNEL_ID",
            "MAX_API_URL", "MAX_CA_FILE", "MAX_WEBHOOK_URL", "MAX_WEBHOOK_HOST",
            "MAX_WEBHOOK_PORT", "MAX_WEBHOOK_SECRET", "MAX_WEBHOOK_PATH", "TG_POST_CHAT_ID",
            "DB_PATH", "HEARTBEAT_FILE", "PROXY_URL", "REMIND_AFTER_HOURS", "REMIND_MAX",
            "NOTIFICATION_TIMEZONE", "NOTIFICATION_START_HOUR", "NOTIFICATION_END_HOUR",
            "REMIND_CHECK_MINUTES", "ASSIGNMENT_SILENCE_HOURS", "POLLING_TIMEOUT",
            "REQUEST_TIMEOUT", "LEARN_HALF_LIFE_DAYS", "LEARN_INFLUENCE", "LEARN_WEIGHTS",
            "Role", "DEFAULT_ROLES", "MONTHS_GEN", "MONTHS_NOM",
        ]
        for name in names:
            self.assertTrue(hasattr(config, name), name)
        keys = [r.key for r in config.DEFAULT_ROLES]
        self.assertEqual(keys, ["director", "camera", "sound", "stream", "worship", "words"])

    def test_env_str_strips_quotes_comments_and_whitespace(self):
        cfg = self.reload_with({
            "BOT_TOKEN": '  "123:abc # real"  ',
            "PROXY_URL": '"http://127.0.0.1:1081"  # мой прокси',
            "NOTIFICATION_TIMEZONE": " 'Europe/Moscow' ",
            "PUBLISH_CHAT_ID": " -100123 # канал",
            "TG_POST_CHAT_ID": " @channel ",
            "MAX_BOT_TOKEN": " tok # хвост",
            "MAX_API_URL": " https://example.test/api ",
            "ADMINS": " 1, 2 # админы",
        })
        self.assertEqual(cfg.BOT_TOKEN, "123:abc # real")
        self.assertEqual(cfg.PROXY_URL, "http://127.0.0.1:1081")
        self.assertEqual(cfg.NOTIFICATION_TIMEZONE, "Europe/Moscow")
        self.assertEqual(cfg.PUBLISH_CHAT_ID, "-100123")
        self.assertEqual(cfg.TG_POST_CHAT_ID, "@channel")
        self.assertEqual(cfg.MAX_BOT_TOKEN, "tok")
        self.assertEqual(cfg.MAX_API_URL, "https://example.test/api")
        self.assertEqual(cfg.ADMINS, {1, 2})
        # Без пробела перед # символ # внутри значения не срезается
        self.assertEqual(self.reload_with({"BOT_TOKEN": "123:abc#real"}).BOT_TOKEN, "123:abc#real")

    def test_empty_numeric_env_uses_defaults(self):
        cfg = self.reload_with({
            "REMIND_MAX": "", "POLLING_TIMEOUT": "", "REMIND_CHECK_MINUTES": "   ",
            "LEARN_INFLUENCE": "", "MAX_WEBHOOK_PORT": "", "REQUEST_TIMEOUT": "",
        })
        self.assertEqual(cfg.REMIND_MAX, 1)
        self.assertEqual(cfg.POLLING_TIMEOUT, 15)
        self.assertEqual(cfg.REMIND_CHECK_MINUTES, 30.0)
        self.assertEqual(cfg.LEARN_INFLUENCE, 0.7)
        self.assertEqual(cfg.MAX_WEBHOOK_PORT, 8081)
        self.assertEqual(cfg.REQUEST_TIMEOUT, 25)

    def test_numeric_bounds_clamped_and_nan_rejected(self):
        cfg = self.reload_with({
            "REMIND_CHECK_MINUTES": "0",
            "ASSIGNMENT_SILENCE_HOURS": "0",
            "LEARN_HALF_LIFE_DAYS": "0",
            "LEARN_INFLUENCE": "nan",
            "REMIND_MAX": "-5",
            "POLLING_TIMEOUT": "0",
            "REQUEST_TIMEOUT": "1",
            "MAX_WEBHOOK_PORT": "99999",
            "NOTIFICATION_START_HOUR": "30",
            "NOTIFICATION_END_HOUR": "-2",
        })
        self.assertEqual(cfg.REMIND_CHECK_MINUTES, 0.5)
        self.assertEqual(cfg.ASSIGNMENT_SILENCE_HOURS, 0.05)
        self.assertEqual(cfg.LEARN_HALF_LIFE_DAYS, 1.0)
        self.assertEqual(cfg.LEARN_INFLUENCE, 0.7)
        self.assertEqual(cfg.REMIND_MAX, 0)
        self.assertEqual(cfg.POLLING_TIMEOUT, 1)
        self.assertEqual(cfg.REQUEST_TIMEOUT, 5)
        self.assertEqual(cfg.MAX_WEBHOOK_PORT, 65535)
        self.assertEqual(cfg.NOTIFICATION_START_HOUR, 23)
        self.assertEqual(cfg.NOTIFICATION_END_HOUR, 0)

        for bad in ("inf", "-inf", "NaN"):
            self.assertEqual(self.reload_with({"LEARN_INFLUENCE": bad}).LEARN_INFLUENCE, 0.7)
        cfg2 = self.reload_with({
            "POLLING_TIMEOUT": "999", "MAX_WEBHOOK_PORT": "0",
            "NOTIFICATION_START_HOUR": "-1", "NOTIFICATION_END_HOUR": "25",
        })
        self.assertEqual(cfg2.POLLING_TIMEOUT, 50)
        self.assertEqual(cfg2.MAX_WEBHOOK_PORT, 1)
        self.assertEqual(cfg2.NOTIFICATION_START_HOUR, 0)
        self.assertEqual(cfg2.NOTIFICATION_END_HOUR, 24)

    def test_remind_after_hours_has_no_hidden_24_floor(self):
        self.assertEqual(self.reload_with({"REMIND_AFTER_HOURS": "12"}).REMIND_AFTER_HOURS, 12.0)
        self.assertEqual(self.reload_with({"REMIND_AFTER_HOURS": "0.1"}).REMIND_AFTER_HOURS, 0.5)
        self.assertEqual(self.reload_with({"REMIND_AFTER_HOURS": "abc"}).REMIND_AFTER_HOURS, 24.0)

    def test_webhook_requires_secret(self):
        cfg = self.reload_with({"MAX_WEBHOOK_URL": "https://bot.example.test/max/webhook"})
        self.assertEqual(cfg.MAX_WEBHOOK_URL, "")
        cfg2 = self.reload_with({
            "MAX_WEBHOOK_URL": "https://bot.example.test/max/webhook",
            "MAX_WEBHOOK_SECRET": "secret_123",
            "MAX_WEBHOOK_PATH": "custom/hook/",
        })
        self.assertEqual(cfg2.MAX_WEBHOOK_URL, "https://bot.example.test/max/webhook")
        self.assertEqual(cfg2.MAX_WEBHOOK_PATH, "/custom/hook")


class EnvExampleTests(unittest.TestCase):
    def test_no_inline_comments_and_systemd_parser_clean(self):
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        parsed: dict[str, str] = {}
        for lineno, line in enumerate(text.splitlines(), 1):
            self.assertEqual(line, line.rstrip(), f"хвостовой пробел в строке {lineno}")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            self.assertIn("=", stripped, f"не KEY=value в строке {lineno}: {line}")
            key, value = stripped.split("=", 1)
            self.assertNotIn(" #", value, f"inline-комментарий в строке {lineno}")
            self.assertEqual(value, value.strip(), f"пробелы вокруг значения в строке {lineno}")
            parsed[key] = value  # ровно так видит строки systemd EnvironmentFile

        self.assertIn("PROXY_URL", parsed)
        self.assertEqual(parsed["PROXY_URL"], "")
        self.assertEqual(parsed["NOTIFICATION_TIMEZONE"], "Europe/Moscow")
        self.assertEqual(parsed["BOT_TOKEN"], "")
        self.assertIn("socks5h://", text)
        self.assertIn("https://", text)
        self.assertIn("MAX_WEBHOOK_SECRET", text)

        with patch.dict(os.environ, parsed, clear=True):
            cfg = importlib.reload(config)
            self.assertEqual(cfg.BOT_TOKEN, "")
            self.assertEqual(cfg.PROXY_URL, "")
            self.assertEqual(cfg.NOTIFICATION_TIMEZONE, "Europe/Moscow")
            self.assertEqual(cfg.MAX_WEBHOOK_PORT, 8081)
            self.assertEqual(cfg.ADMINS, set())
        with patch.dict(os.environ, {}, clear=True):
            importlib.reload(config)


class SeedAndImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = patch.object(db, "DB_PATH", str(self.dir / "bot.db"))
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init()

    def write_json(self, name: str, data) -> str:
        path = self.dir / name
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def make_team(self, name: str) -> int:
        tid = db.create_team(name)
        seed._add_default_roles(tid)
        return tid

    def test_seed_example_idempotent_and_string_mastery(self):
        path = str(ROOT / "people.example.json")
        tid1 = run_quiet(seed.main, path, "Команда Сид")
        count = len(db.all_people(tid1))
        self.assertGreater(count, 0)
        tid2 = run_quiet(seed.main, path, "Команда Сид")
        self.assertEqual(tid1, tid2)
        self.assertEqual(len(db.all_people(tid2)), count)
        self.assertEqual(len(db.all_teams()), 1)
        for person in db.all_people(tid1):
            skills = db.skills_of(person["id"])
            for skill in skills:
                self.assertIn(skill["mastery"], ("responsible", "trainee"))
            trainees = [s for s in skills if s["mastery"] == "trainee"]
            self.assertLessEqual(len(trainees), 1)

    def test_seed_trainee_suffix_and_validation_before_write(self):
        p = self.write_json("p.json", [
            {"name": "Тест", "username": "Test_Nick", "roles": ["camera", "sound?"]},
        ])
        tid = run_quiet(seed.main, p, "Команда Т")
        person = next(r for r in db.all_people(tid) if r["username"].lower() == "test_nick")
        levels = {r["role"]: r["mastery"] for r in db.skills_of(person["id"])}
        self.assertEqual(levels, {"camera": "responsible", "sound": "trainee"})

        # Регистр ника и @ не создают дубль; лишний стажёрский навык заменяется
        person_row = next(r for r in db.all_people(tid) if r["username"].lower() == "test_nick")
        self.assertIsNotNone(person_row)
        p2 = self.write_json("p2.json", [
            {"name": "Тест Обновлён", "username": "@TEST_nick", "roles": ["director?"]},
        ])
        run_quiet(seed.main, p2, "Команда Т")
        self.assertEqual(len(db.all_people(tid)), 1)
        levels2 = {r["role"]: r["mastery"] for r in db.skills_of(person["id"])}
        self.assertEqual(levels2, {"director": "trainee"})

        bad_trainees = self.write_json("bad.json", [
            {"name": "Двойной", "username": "double_trainee", "roles": ["camera?", "sound?"]},
        ])
        with self.assertRaises(SystemExit):
            run_quiet(seed.main, bad_trainees, "Команда Т")
        self.assertEqual(len(db.all_people(tid)), 1, "человек не должен записаться при ошибке валидации")

        bad_role = self.write_json("bad_role.json", [
            {"name": "Чужая", "username": "bad_role", "roles": ["no_such_role"]},
        ])
        with self.assertRaises(SystemExit):
            run_quiet(seed.main, bad_role, "Команда Т")
        self.assertEqual(len(db.all_people(tid)), 1)

    def test_import_history_team_scoped_and_overwrite_rules(self):
        tid_a = self.make_team("Альфа")
        tid_b = self.make_team("Бета")
        pid_b = db.add_person(tid_b, "Человек Б", "same_nick", [("camera", "responsible")])
        sched_b = db.create_schedule(tid_b, "2026-08-02")
        db.put_assignment(sched_b, "camera", 0, pid_b, "confirmed")
        db.set_schedule_status(sched_b, "published")

        payload = {
            "people": [
                {"name": "Аня Пример", "username": "example_a1", "roles": ["director"]},
                {"name": "Боря Пример", "username": "example_b1", "roles": ["camera"]},
            ],
            "history": {"2026-08-02": {"director": ["example_a1"], "camera": ["example_b1"]}},
        }
        path = self.write_json("history.json", payload)

        with patch.object(sys, "argv", ["import_history.py", path, "--team-id", str(tid_a)]):
            run_quiet(import_history.main_cli)
        sched_a = db.get_schedule(tid_a, "2026-08-02")
        self.assertIsNotNone(sched_a)
        self.assertEqual(sched_a["status"], "published")
        rows = db.assignments_of(sched_a["id"])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["status"] == "confirmed" for r in rows))

        # Команда Б не тронута ни людьми/навыками, ни расписанием
        self.assertEqual(len(db.all_people(tid_b)), 1)
        skills_b = db.skills_of(pid_b)
        self.assertEqual([(s["role"], s["mastery"]) for s in skills_b], [("camera", "responsible")])
        self.assertEqual(len(db.assignments_of(sched_b)), 1)

        # Без --overwrite существующая дата не перезаписывается и навыки не снимаются
        pid_a = next(r for r in db.all_people(tid_a) if r["username"] == "example_a1")["id"]
        db.set_skill(pid_a, "sound", "responsible")
        payload["people"][0]["roles"] = ["camera"]
        payload["history"]["2026-08-02"]["camera"].append("example_a1")
        path2 = self.write_json("history2.json", payload)
        with self.assertRaises(SystemExit):
            run_quiet(import_history.import_history, path2, team_id=tid_a, overwrite=False)
        self.assertEqual(len(db.assignments_of(sched_a["id"])), 2)
        self.assertIn("sound", {s["role"] for s in db.skills_of(pid_a)})

        # Без overwrite поверх новой даты чужие навыки тоже не снимаются
        only_new_date = {
            "people": payload["people"],
            "history": {"2026-08-09": {"director": ["example_a1"]}},
        }
        path3 = self.write_json("history3.json", only_new_date)
        run_quiet(import_history.import_history, path3, team_id=tid_a, overwrite=False)
        self.assertIn("sound", {s["role"] for s in db.skills_of(pid_a)})

        # С --overwrite расписание пересоздаётся, навыки приводятся к JSON
        run_quiet(import_history.import_history, path2, team_id=tid_a, overwrite=True)
        sched_a2 = db.get_schedule(tid_a, "2026-08-02")
        self.assertEqual(len(db.assignments_of(sched_a2["id"])), 3)
        self.assertNotIn("sound", {s["role"] for s in db.skills_of(pid_a)})

        # Чужая команда по-прежнему нетронута
        self.assertEqual(len(db.assignments_of(sched_b)), 1)

    def test_import_history_requires_team_and_validates_atomically(self):
        tid = self.make_team("Проверка")
        path = self.write_json("h.json", {"history": {"2026-09-01": {"director": ["ghost_nick"]}}})
        with self.assertRaises(SystemExit):
            import_history.main(path)
        with self.assertRaises(SystemExit):
            run_quiet(import_history.import_history, path, team_id=999999)
        with self.assertRaises(SystemExit):
            run_quiet(import_history.import_history, path, team_id=tid)  # неизвестный ник
        self.assertIsNone(db.get_schedule(tid, "2026-09-01"))
        self.assertEqual(db.all_people(tid), [])

        bad_date = self.write_json("bad_date.json", {"history": {"01.09.2026": {}}})
        with self.assertRaises(SystemExit):
            run_quiet(import_history.import_history, bad_date, team_id=tid)
        bad_role = self.write_json("bad_role_h.json", {
            "history": {"2026-09-01": {"unknown_role": []}},
        })
        with self.assertRaises(SystemExit):
            run_quiet(import_history.import_history, bad_role, team_id=tid)

        # Существующий человек команды может быть найден по нику без people
        pid = db.add_person(tid, "Существующий", "existing_nick", [("sound", "responsible")])
        ok_path = self.write_json("ok_h.json", {
            "history": {"2026-09-01": {"sound": ["Existing_Nick"]}},
        })
        run_quiet(import_history.import_history, ok_path, team_id=tid)
        sched = db.get_schedule(tid, "2026-09-01")
        self.assertEqual(db.assignments_of(sched["id"])[0]["person_id"], pid)

    def test_no_hardcoded_personal_nicks_in_sources(self):
        sources = (
            (ROOT / "import_history.py").read_text(encoding="utf-8")
            + (ROOT / "seed.py").read_text(encoding="utf-8")
            + (ROOT / "people.example.json").read_text(encoding="utf-8")
        )
        for nick in OLD_NICKS:
            self.assertNotIn(nick, sources)


class BackupTests(unittest.TestCase):
    def test_backup_atomic_gzip_integrity_permissions_and_rotation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            src = root / "bot.db"
            conn = sqlite3.connect(src)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('сохранено')")
            conn.commit()
            dest = root / "backups"
            dest.mkdir()
            os.chmod(dest, 0o755)
            old = dest / "media_bot_2000-01-01_000000.db.gz"
            old.write_bytes(b"old")
            old_ts = time.time() - 40 * 86400
            os.utime(old, (old_ts, old_ts))

            out1 = backup_mod.create_backup(src, dest)
            out2 = backup_mod.create_backup(src, dest)
            self.assertNotEqual(out1, out2, "два бэкапа подряд не должны перетирать друг друга")
            self.assertFalse(old.exists(), "старый архив должен быть удалён ротацией")
            for archive in (out1, out2):
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
                raw_db = root / f"unpacked_{archive.name}.db"
                with gzip.open(archive, "rb") as f_in, open(raw_db, "wb") as f_out:
                    shutil.copyfileobj(f_in, f_out)
                check = sqlite3.connect(raw_db)
                self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(check.execute("SELECT v FROM t").fetchone()[0], "сохранено")
                check.close()
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o700)
            leftovers = [p.name for p in dest.iterdir() if p.suffix != ".gz"]
            self.assertEqual(leftovers, [])
            conn.close()

    def test_backup_sh_wrapper_and_env_paths(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "b.db"
            conn = sqlite3.connect(src)
            conn.execute("CREATE TABLE x (a INTEGER)")
            conn.commit()
            conn.close()
            dest = Path(d) / "arch"
            with patch.dict(os.environ, {"DB_PATH": str(src), "BACKUP_DIR": str(dest)}):
                rc = run_quiet(backup_mod.main, [])
            self.assertEqual(rc, 0)
            dest2 = Path(d) / "arch_sh"
            proc = subprocess.run(
                ["bash", str(ROOT / "deploy/backup.sh"), str(src), str(dest2)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(list(dest2.glob("media_bot_*.db.gz"))), 1)


class TelegramIpTests(unittest.TestCase):
    def test_clean_env_and_proxy_schemes(self):
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text(
                'PROXY_URL="https://proxy.example.test:8443" # комментарий\nBOT_TOKEN= 123:abc # токен\n',
                encoding="utf-8",
            )
            with patch.object(telegram_ip, "ENV", env_file):
                self.assertEqual(telegram_ip.proxy(), "https://proxy.example.test:8443")
                self.assertEqual(telegram_ip.env_value("BOT_TOKEN"), "123:abc")
            for scheme in ("http", "https", "socks5", "socks5h"):
                env_file.write_text(f"PROXY_URL={scheme}://127.0.0.1:1080\n", encoding="utf-8")
                with patch.object(telegram_ip, "ENV", env_file):
                    self.assertEqual(telegram_ip.proxy(), f"{scheme}://127.0.0.1:1080")

    def test_works_hides_token_in_stdin_and_requires_200_and_ok(self):
        secret_tok = "123456:SECRET_TOKEN_VALUE"
        with patch.object(
            telegram_ip.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, stdout='{"ok": true}\n200', stderr=""),
        ) as run_mock:
            self.assertTrue(telegram_ip.works("149.154.167.220", secret_tok))
            args, kwargs = run_mock.call_args
            cmd = args[0]
            self.assertFalse(any(secret_tok in part for part in cmd), f"токен в argv: {cmd}")
            self.assertIn("-K", cmd)
            self.assertIn(secret_tok, kwargs["input"])

        for output in ('{"ok": true}\n502', '{"ok": false}\n200', 'not json\n200'):
            with patch.object(
                telegram_ip.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=output, stderr=""),
            ):
                self.assertFalse(telegram_ip.works("149.154.167.220", secret_tok))

    def test_write_hosts_preserves_unrelated_lines_modes_and_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            hosts = Path(d) / "hosts"
            hosts.write_text(
                "127.0.0.1 localhost\n"
                "149.154.1.1 api.telegram.org\n"
                "# заметка про api.telegram.org\n"
                "10.0.0.5 other.host example.invalid\n"
                "# telegram-ip старый маркер\n"
                "149.154.1.2 api.telegram.org # старая запись\n",
                encoding="utf-8",
            )
            os.chmod(hosts, 0o640)
            telegram_ip.write_hosts("149.154.167.220", hosts_path=hosts)
            text = hosts.read_text(encoding="utf-8")
            self.assertIn("127.0.0.1 localhost", text)
            self.assertIn("# заметка про api.telegram.org", text)
            self.assertIn("10.0.0.5 other.host example.invalid", text)
            self.assertNotIn("149.154.1.1", text)
            self.assertNotIn("149.154.1.2", text)
            self.assertIn("149.154.167.220 api.telegram.org", text)
            self.assertEqual(stat.S_IMODE(hosts.stat().st_mode), 0o640)
            self.assertFalse(list(Path(d).glob(".hosts-*")))

            with patch.object(telegram_ip.os, "replace", side_effect=OSError(errno.EBUSY, "busy")):
                telegram_ip.write_hosts("149.154.167.221", hosts_path=hosts)
            text2 = hosts.read_text(encoding="utf-8")
            self.assertIn("149.154.167.221 api.telegram.org", text2)
            self.assertNotIn("149.154.167.220", text2)
            self.assertEqual(stat.S_IMODE(hosts.stat().st_mode), 0o640)

    def test_dead_proxy_exits_zero_without_touching_hosts(self):
        with patch.object(telegram_ip, "proxy", return_value="http://127.0.0.1:1081"), \
             patch.object(telegram_ip, "proxy_alive", return_value=False), \
             patch.object(telegram_ip, "write_hosts") as wh_mock, \
             patch.object(telegram_ip.subprocess, "run") as run_mock:
            rc = telegram_ip.main()
        self.assertEqual(rc, 0)
        wh_mock.assert_not_called()
        run_mock.assert_not_called()


class WatchdogTests(unittest.TestCase):
    def test_proxy_ok_uses_fail_flag_and_timeout(self):
        with patch.object(
            watchdog.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 22, stdout="", stderr=""),
        ) as run_mock:
            self.assertFalse(watchdog.proxy_ok("http://127.0.0.1:1081"))
            cmd = run_mock.call_args[0][0]
            self.assertIn("-f", cmd)
            self.assertIn("--max-time", cmd)

    def test_proxy_backoff_state_0600_and_recovery_resets(self):
        with tempfile.TemporaryDirectory() as d:
            hb = Path(d) / "heartbeat"
            hb.write_text("x", encoding="utf-8")
            t0 = time.time()
            os.utime(hb, (t0 - 1000, t0 - 1000))
            state_file = Path(d) / "state" / "wd.json"
            env_file = Path(d) / ".env"
            env_file.write_text("PROXY_URL=http://127.0.0.1:1081 # прокси\n", encoding="utf-8")

            restarts: list[str] = []

            def fake_run(cmd, **kwargs):
                restarts.append(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(watchdog, "HEARTBEAT", hb), \
                 patch.object(watchdog, "ENV", env_file), \
                 patch.object(watchdog, "STATE_FILE", state_file), \
                 patch.object(watchdog, "proxy_ok", return_value=False), \
                 patch.object(watchdog.time, "time", return_value=t0), \
                 patch.object(watchdog.subprocess, "run", side_effect=fake_run):
                for offset in (0, 300, 600):
                    with patch.object(watchdog.time, "time", return_value=t0 + offset):
                        watchdog.main()
                self.assertEqual(restarts, ["xray-client", "xray-client", "xray-client"])
                self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)

                # После 3 попыток ближайшие 5 минут рестарта нет
                with patch.object(watchdog.time, "time", return_value=t0 + 900):
                    watchdog.main()
                self.assertEqual(restarts.count("xray-client"), 3)

                # Через 30 минут после последней попытки — редкий повтор
                with patch.object(watchdog.time, "time", return_value=t0 + 600 + 1800):
                    watchdog.main()
                self.assertEqual(restarts.count("xray-client"), 4)

            # Прокси восстановился: счётчик сбрасывается, зависший бот перезапускается
            with patch.object(watchdog, "HEARTBEAT", hb), \
                 patch.object(watchdog, "ENV", env_file), \
                 patch.object(watchdog, "STATE_FILE", state_file), \
                 patch.object(watchdog, "proxy_ok", return_value=True), \
                 patch.object(watchdog.subprocess, "run", side_effect=fake_run):
                watchdog.main()
            self.assertEqual(restarts[-1], "media-bot")
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["attempts"], 0)


class SystemdDockerAndScriptTests(unittest.TestCase):
    def test_shell_syntax_and_python_syntax(self):
        scripts = list((ROOT / "deploy").glob("*.sh")) + list((ROOT / "deploy/xray").glob("*.sh"))
        self.assertGreaterEqual(len(scripts), 4)
        for script in scripts:
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")
        with tempfile.TemporaryDirectory() as d:
            for py in (ROOT / "deploy").glob("*.py"):
                import py_compile
                py_compile.compile(str(py), cfile=str(Path(d) / f"{py.name}.pyc"), doraise=True)

    def test_media_bot_unit_hardening_and_paths(self):
        unit = (ROOT / "deploy/media-bot.service").read_text(encoding="utf-8")
        for directive in (
            "User=mediabot", "Group=mediabot", "UMask=0077",
            "Restart=always", "RestartSec=5", "TimeoutStopSec=25",
            "NoNewPrivileges=true", "PrivateTmp=true", "ProtectHome=true", "ProtectSystem=strict",
            "ReadWritePaths=/opt/media_bot/data", "EnvironmentFile=/opt/media_bot/.env",
            "HEARTBEAT_FILE=/opt/media_bot/data/heartbeat",
        ):
            self.assertIn(directive, unit)
        self.assertNotIn("/opt/media_bot/data/media_bot.db", unit)

    def test_backup_units(self):
        svc = (ROOT / "deploy/media-bot-backup.service").read_text(encoding="utf-8")
        timer = (ROOT / "deploy/media-bot-backup.timer").read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", svc)
        self.assertIn("User=mediabot", svc)
        self.assertIn("Group=mediabot", svc)
        self.assertIn("ExecStart=/usr/bin/python3 /opt/media_bot/deploy/backup.py", svc)
        self.assertIn("OnCalendar=*-*-* 04:00:00", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_docker_non_root_and_compose_consistent(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("USER root", dockerfile)
        self.assertIn('ENTRYPOINT ["python", "/app/docker_entrypoint.py"]', dockerfile)
        self.assertIn("docker_entrypoint.py", dockerfile + "")
        self.assertIn("--uid 10001", dockerfile)
        self.assertIn("HEARTBEAT_FILE=/data/heartbeat", dockerfile)
        self.assertIn("DB_PATH=/data/media_bot.db", dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        health_line = [line for line in dockerfile.splitlines() if "CMD python -c" in line]
        self.assertTrue(health_line and "curl" not in health_line[0])
        self.assertIn('user: "0:0"', compose)
        self.assertIn("HEARTBEAT_FILE: /data/heartbeat", compose)
        self.assertIn("DB_PATH: /data/media_bot.db", compose)
        self.assertIn("TZ: Europe/Moscow", compose)

    def test_docker_entrypoint_chowns_data_and_drops_privileges(self):
        import docker_entrypoint
        chowned = []
        calls = []
        with (
            patch("os.geteuid", return_value=0),
            patch("os.path.isdir", return_value=True),
            patch("os.chmod"),
            patch("os.walk", return_value=[("/tmp/fake_data", [], ["media_bot.db"])]),
            patch("os.chown", side_effect=lambda p, u, g, **kw: chowned.append((p, u, g))),
            patch("os.setgroups", side_effect=lambda g: calls.append(("setgroups", g))),
            patch("os.setgid", side_effect=lambda g: calls.append(("setgid", g))),
            patch("os.setuid", side_effect=lambda u: calls.append(("setuid", u))),
            patch("os.execvpe", side_effect=lambda exe, argv, env: calls.append(("exec", argv))),
            patch("sys.argv", ["python", "bot.py"]),
        ):
            docker_entrypoint.prepare_and_exec("/tmp/fake_data")
        self.assertIn(("/tmp/fake_data/media_bot.db", 10001, 10001), chowned)
        self.assertIn(("setuid", 10001), calls)
        self.assertLess(calls.index(("setgroups", [])), calls.index(("setuid", 10001)))
        self.assertIn(("exec", [docker_entrypoint.sys.executable, "bot.py"]), calls)

    def test_install_xray_integrity_check_kept(self):
        text = (ROOT / "deploy/xray/install_xray.sh").read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", text)
        self.assertIn(".dgst", text)
        self.assertIn("sha256sum", text)

    def test_workflows_gates_and_permissions(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("pull_request:", ci)
        self.assertIn("push:", ci)
        self.assertIn("branches: [main]", ci)
        self.assertIn("check:", ci)
        self.assertIn('"3.11"', ci)
        self.assertIn('"3.13"', ci)
        self.assertIn("--fail-under=40", ci)
        self.assertIn("bash -n", ci)
        self.assertIn("py_compile deploy/*.py", ci)
        self.assertIn("contents: read", ci)

        dep = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertIn("verify:", dep)
        self.assertIn("needs: verify", dep)
        self.assertIn("permissions:\n  contents: read", dep)
        self.assertIn("timeout-minutes:", dep)
        self.assertIn("vars.DEPLOY_KNOWN_HOSTS || secrets.DEPLOY_KNOWN_HOSTS", dep)
        self.assertNotIn("ssh-keyscan", dep)
        self.assertIn("merge-base --is-ancestor", dep)
        self.assertIn("chmod 600 ~/.ssh/known_hosts", dep)
        # Имя required check из CI не должно дублироваться отдельным job в deploy.yml
        self.assertNotIn("check (3.11)", dep)


class InstallScriptRunTests(unittest.TestCase):
    def test_install_units_timers_and_missing_env_guard(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            app = base / "app with spaces"
            app.mkdir()
            (app / "requirements.txt").write_text("aiogram\n", encoding="utf-8")
            units_dir = base / "units"
            backup_dir = base / "backups"
            log_file = base / "systemctl.log"
            bin_dir = base / "bin"
            bin_dir.mkdir()

            def make_stub(name: str, body: str) -> None:
                p = bin_dir / name
                p.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
                p.chmod(0o755)

            make_stub("apt-get", "exit 0")
            make_stub("timedatectl", "exit 0")
            make_stub("id", "exit 0")
            make_stub("chown", "exit 0")
            make_stub("sleep", "exit 0")
            make_stub(
                "python3",
                'if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then\n'
                '  mkdir -p "$3/bin"\n'
                '  printf "#!/usr/bin/env bash\\nexit 0\\n" > "$3/bin/pip"\n'
                '  chmod +x "$3/bin/pip"\n'
                'fi\nexit 0',
            )
            make_stub(
                "systemctl",
                f'echo "$@" >> "{log_file}"\n'
                'if [ "${1:-}" = "--no-pager" ] || [ "${2:-}" = "status" ] || [ "${1:-}" = "status" ]; then\n'
                '  for i in $(seq 1 20); do echo "line $i"; done\n'
                'fi\nexit 0',
            )

            env = dict(os.environ)
            env.update({
                "PATH": str(bin_dir) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
                "APP_DIR": str(app),
                "UNIT_DIR": str(units_dir),
                "BACKUP_DIR": str(backup_dir),
            })
            script = str(ROOT / "deploy/install.sh")

            first = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
            self.assertNotEqual(first.returncode, 0)
            self.assertIn("BOT_TOKEN", first.stderr)
            self.assertFalse(log_file.exists() and "enable --now" in log_file.read_text(encoding="utf-8"))
            expected_units = {
                "media-bot.service", "watchdog.service", "watchdog.timer",
                "telegram-ip.service", "telegram-ip.timer",
                "media-bot-backup.service", "media-bot-backup.timer",
            }
            self.assertTrue(expected_units.issubset({p.name for p in units_dir.iterdir()}))
            self.assertEqual(stat.S_IMODE(backup_dir.stat().st_mode), 0o700)

            (app / ".env").write_text("BOT_TOKEN=123456:clean_token\n", encoding="utf-8")
            second = subprocess.run(["bash", script], env=env, capture_output=True, text=True)
            self.assertEqual(second.returncode, 0, second.stderr)
            sys_calls = log_file.read_text(encoding="utf-8")
            expected_enable = (
                "enable --now media-bot.service watchdog.timer telegram-ip.timer media-bot-backup.timer"
            )
            self.assertIn(expected_enable, sys_calls)
            self.assertIn("status media-bot", sys_calls)
            self.assertEqual(stat.S_IMODE((app / ".env").stat().st_mode), 0o640)


class UpdateScriptRunTests(unittest.TestCase):
    OLD_SHA = "1111111111111111111111111111111111111111"
    NEW_SHA = "2222222222222222222222222222222222222222"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.app = self.base / "app dir"
        self.app.mkdir()
        self.backup_dir = self.base / "backups"
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.events = self.base / "events.log"
        (self.app / "data").mkdir()
        self.hb = self.app / "data" / "heartbeat"
        self.hb.write_text("old", encoding="utf-8")
        old_time = time.time() - 3600
        os.utime(self.hb, (old_time, old_time))

        self.db_path = self.app / "data" / "media_bot.db"
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE answers (val TEXT)")
        conn.execute("INSERT INTO answers VALUES ('before_deploy')")
        conn.commit()
        conn.close()

        venv_bin = self.app / ".venv/bin"
        venv_bin.mkdir(parents=True)
        pip = venv_bin / "pip"
        pip.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        pip.chmod(0o755)

        (self.app / "requirements.txt").write_text("", encoding="utf-8")
        self._write_stubs()

    def _write_stubs(self) -> None:
        def py_stub(name: str, body: str) -> None:
            p = self.bin_dir / name
            p.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
            p.chmod(0o755)

        py_stub("git", f'''
import json, os, pathlib, sys
events = pathlib.Path({str(self.events)!r})
state_p = pathlib.Path({str(self.base / "git_state.json")!r})
events.open("a").write("git " + " ".join(sys.argv[1:]) + "\\n")
if state_p.exists():
    st = json.loads(state_p.read_text())
else:
    st = {{"head": {self.OLD_SHA!r}}}
args = sys.argv[1:]
i = 0
while i < len(args) and args[i] == "-c":
    i += 2
cmd_args = args[i:]
cmd = cmd_args[0] if cmd_args else ""
if cmd == "rev-parse":
    if "FETCH_HEAD" in cmd_args:
        print({self.NEW_SHA!r})
    elif "--short" in cmd_args:
        print(st["head"][:7])
    else:
        print(st["head"])
elif cmd == "fetch":
    if os.environ.get("STUB_FETCH_FAIL") == "1":
        sys.stderr.write("network down\\n")
        sys.exit(1)
elif cmd == "reset":
    st["head"] = cmd_args[-1]
    state_p.write_text(json.dumps(st))
elif cmd == "cat-file":
    pass
sys.exit(0)
''')

        py_stub("systemctl", f'''
import json, os, pathlib, sqlite3, sys, time
events = pathlib.Path({str(self.events)!r})
args = sys.argv[1:]
events.open("a").write("systemctl " + " ".join(args) + "\\n")
svc_p = pathlib.Path({str(self.base / "svc.json")!r})
svc = json.loads(svc_p.read_text()) if svc_p.exists() else {{"active": True}}
cmd = args[0] if args else ""
if cmd == "stop":
    svc["active"] = False
elif cmd == "start":
    svc["active"] = True
    gs_p = pathlib.Path({str(self.base / "git_state.json")!r})
    head = json.loads(gs_p.read_text())["head"] if gs_p.exists() else {self.OLD_SHA!r}
    if os.environ.get("STUB_HEALTH_FAIL") == "1" and head == {self.NEW_SHA!r}:
        db = sqlite3.connect({str(self.db_path)!r})
        db.execute("INSERT INTO answers VALUES ('written_by_broken_bot')")
        db.commit()
        db.close()
        pathlib.Path({str(self.db_path) + "-wal"!r}).write_text("garbage")
        pathlib.Path({str(self.db_path) + "-shm"!r}).write_text("garbage")
    else:
        pathlib.Path({str(self.hb)!r}).write_text(str(time.time()))
elif cmd == "restart":
    svc["active"] = True
elif cmd == "is-active":
    svc_p.write_text(json.dumps(svc))
    sys.exit(0 if svc["active"] else 3)
svc_p.write_text(json.dumps(svc))
sys.exit(0)
''')

        py_stub("journalctl", "import sys\nsys.exit(0)\n")
        make_sh = self.bin_dir / "chown"
        make_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        make_sh.chmod(0o755)
        sleep = self.bin_dir / "sleep"
        sleep.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        sleep.chmod(0o755)

    def run_update(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        for key in ("DB_PATH", "DB_FILE", "HEARTBEAT_FILE"):
            env.pop(key, None)
        env.update({
            "PATH": str(self.bin_dir) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
            "APP_DIR": str(self.app),
            "BACKUP_DIR": str(self.backup_dir),
            "UNIT_DIR": str(self.base / "units"),
            "HEARTBEAT_FILE": str(self.hb),
            "DEPLOY_REF": "main",
        })
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", str(ROOT / "deploy/update.sh")],
            env=env, capture_output=True, text=True, timeout=60,
        )

    def read_events(self) -> list[str]:
        return self.events.read_text(encoding="utf-8").splitlines() if self.events.exists() else []

    def db_values(self) -> list[str]:
        conn = sqlite3.connect(self.db_path)
        vals = [r[0] for r in conn.execute("SELECT val FROM answers ORDER BY rowid")]
        conn.close()
        return vals

    def test_fetch_failure_does_not_stop_service_or_touch_db(self):
        res = self.run_update({"STUB_FETCH_FAIL": "1"})
        self.assertNotEqual(res.returncode, 0)
        events = self.read_events()
        self.assertFalse(any(e.startswith("systemctl stop") for e in events), events)
        self.assertFalse(any(e.startswith("systemctl restart") for e in events), events)
        self.assertFalse(any(e.startswith("systemctl start") for e in events), events)
        self.assertEqual(self.db_values(), ["before_deploy"])
        self.assertFalse((self.backup_dir / "deploy-backup.db").exists())

    def test_invalid_ref_rejected_before_git_and_systemctl(self):
        for bad in ("-evil", "../main", "main;id", "/abs", "a..b"):
            self.events.unlink(missing_ok=True)
            res = self.run_update({"DEPLOY_REF": bad})
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(self.read_events(), [])

    def test_healthcheck_failure_rolls_back_code_db_and_restarts_old_service(self):
        res = self.run_update({"STUB_HEALTH_FAIL": "1"})
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertEqual(combined.count("деплой не удался"), 1, "trap отката не должен вызываться рекурсивно")

        events = self.read_events()
        fetch_idx = next(i for i, e in enumerate(events) if " fetch " in f" {e} ")
        stop_idx = next(i for i, e in enumerate(events) if e.startswith("systemctl stop"))
        self.assertLess(fetch_idx, stop_idx, "git fetch обязан идти до остановки сервиса")
        self.assertTrue(
            events[-1].startswith("systemctl start media-bot") or events[-1].startswith("systemctl is-active")
        )

        git_lines = [e for e in events if e.startswith("git ")]
        self.assertTrue(any(self.OLD_SHA in line and "reset --hard" in line for line in git_lines), git_lines)
        self.assertEqual(self.db_values(), ["before_deploy"], "ответы битого запуска должны быть откачены из бэкапа")
        self.assertFalse(Path(str(self.db_path) + "-wal").exists())
        self.assertFalse(Path(str(self.db_path) + "-shm").exists())
        svc = json.loads((self.base / "svc.json").read_text())
        self.assertTrue(svc["active"])

    def test_successful_update_keeps_new_db_data(self):
        res = self.run_update()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        events = self.read_events()
        self.assertTrue(any(self.NEW_SHA in e and "reset --hard" in e for e in events))
        self.assertNotIn("деплой не удался", res.stdout + res.stderr)
        self.assertNotIn("written_by_broken_bot", self.db_values())


if __name__ == "__main__":
    unittest.main()
