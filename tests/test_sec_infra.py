"""Проверки security-hardening: Docker entrypoint, systemd/скрипты, CI и ротация Xray."""
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docker_entrypoint  # noqa: E402

CHECKOUT_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
SETUP_PYTHON_SHA = "6d4fd22b20465ccc0f7354476588e8df7c9ca0e0"
OLD_UUID_1 = "11111111-1111-1111-1111-111111111111"
OLD_UUID_2 = "22222222-2222-2222-2222-222222222222"


def load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rotate = load_module("sec_rotate_credentials", "deploy/xray/rotate_credentials.py")


def server_fixture() -> dict:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "vless-xhttp",
                "listen": "0.0.0.0",
                "port": 443,
                "protocol": "vless",
                "settings": {
                    "clients": [
                        {"id": OLD_UUID_1, "flow": "", "email": "alice@example.test", "level": 0},
                        {"id": OLD_UUID_2, "flow": "", "email": "bob@example.test", "level": 0},
                    ],
                    "decryption": "none",
                },
                "streamSettings": {
                    "network": "xhttp",
                    "security": "reality",
                    "realitySettings": {
                        "dest": "www.example.com:443",
                        "serverNames": ["www.example.com"],
                        "privateKey": "KEEP_PRIVATE_KEY_UNCHANGED",
                        "shortIds": ["aaaa1111", "bbbb2222"],
                    },
                    "xhttpSettings": {"path": "/api/v2/oldrandom", "mode": "packet-up"},
                },
                "sniffing": {"enabled": True, "destOverride": ["http", "tls"]},
            },
            {
                "tag": "non-vless",
                "port": 10808,
                "protocol": "dokodemo-door",
                "settings": {"address": "1.2.3.4", "port": 53},
            },
        ],
        "outbounds": [{"protocol": "freedom", "tag": "direct"}],
        "routing": {"domainStrategy": "AsIs", "rules": []},
    }


def client_fixture() -> dict:
    data = json.loads((ROOT / "deploy/xray/config.json.example").read_text(encoding="utf-8"))
    user = data["outbounds"][0]["settings"]["vnext"][0]["users"][0]
    user["id"] = OLD_UUID_1
    data["outbounds"][0]["streamSettings"]["realitySettings"]["shortId"] = "0011223344556677"
    data["outbounds"][0]["streamSettings"]["xhttpSettings"]["path"] = "/api/v2/oldclientpath"
    return data


class DockerEntrypointSecurityTests(unittest.TestCase):
    def test_drop_order_setgroups_before_setuid_and_execvpe(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            data_dir = Path(d) / "data"
            data_dir.mkdir(mode=0o755)
            os.chmod(data_dir, 0o755)
            (data_dir / "sub").mkdir()
            (data_dir / "sub" / "bot.db").write_text("db", encoding="utf-8")

            chowned: list[tuple[str, int, int]] = []
            events: list[tuple] = []
            with (
                patch("os.geteuid", return_value=0),
                patch("os.chown", side_effect=lambda p, u, g, **kw: chowned.append((str(p), u, g))),
                patch("os.setgroups", side_effect=lambda g: events.append(("setgroups", list(g)))),
                patch("os.setgid", side_effect=lambda g: events.append(("setgid", g))),
                patch("os.setuid", side_effect=lambda u: events.append(("setuid", u))),
                patch("os.execvpe", side_effect=lambda exe, argv, env: events.append(("exec", exe, list(argv)))),
                patch("sys.argv", ["docker_entrypoint.py", "bot.py"]),
            ):
                docker_entrypoint.prepare_and_exec(str(data_dir))

            self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)
            self.assertIn((str(data_dir / "sub" / "bot.db"), 10001, 10001), chowned)
            self.assertEqual(events[0], ("setgroups", []))
            self.assertEqual(events[1], ("setgid", 10001))
            self.assertEqual(events[2], ("setuid", 10001))
            self.assertEqual(
                events[3],
                ("exec", docker_entrypoint.sys.executable, [docker_entrypoint.sys.executable, "bot.py"]),
            )

    def test_symlink_targets_outside_data_are_never_chowned(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            outside = base / "outside"
            outside.mkdir()
            outside_file = outside / "host_etc_file"
            outside_file.write_text("host data", encoding="utf-8")

            data_dir = base / "data"
            (data_dir / "real_sub").mkdir(parents=True)
            (data_dir / "real_sub" / "db.sqlite").write_text("x", encoding="utf-8")
            link_file = data_dir / "link_to_outside_file"
            link_file.symlink_to(outside_file)
            link_dir = data_dir / "link_to_outside_dir"
            link_dir.symlink_to(outside, target_is_directory=True)

            chowned: list[str] = []
            with (
                patch("os.geteuid", return_value=0),
                patch("os.chown", side_effect=lambda p, u, g, **kw: chowned.append(str(p))),
                patch("os.setgroups"), patch("os.setgid"), patch("os.setuid"),
                patch("os.execvpe"),
            ):
                docker_entrypoint.prepare_and_exec(str(data_dir))

            chowned_real = {str(Path(p)) for p in chowned}
            self.assertNotIn(str(outside_file), chowned_real)
            self.assertNotIn(str(outside), chowned_real)
            self.assertNotIn(str(link_file), chowned_real)
            self.assertNotIn(str(link_dir), chowned_real)
            self.assertIn(str(data_dir / "real_sub" / "db.sqlite"), chowned_real)
            self.assertIn(str(data_dir), chowned_real)
            self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)

    def test_non_root_entrypoint_does_not_reapply_setuid(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            with (
                patch("os.geteuid", return_value=10001),
                patch("os.chown") as chown_mock,
                patch("os.setgroups") as groups_mock,
                patch("os.setgid") as gid_mock,
                patch("os.setuid") as uid_mock,
                patch("os.execvpe") as exec_mock,
            ):
                docker_entrypoint.prepare_and_exec(d)
            chown_mock.assert_not_called()
            groups_mock.assert_not_called()
            gid_mock.assert_not_called()
            uid_mock.assert_not_called()
            exec_mock.assert_called_once()


class RotateCredentialsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg_path = self.dir / "config.json"
        self.original = server_fixture()
        self.cfg_path.write_text(json.dumps(self.original, indent=2), encoding="utf-8")
        os.chmod(self.cfg_path, 0o640)

        self.calls: list[list[str]] = []
        self.xray_rc = 0
        self.active_rc = 0

        def fake_run(cmd, **kwargs):
            self.calls.append(list(cmd))
            if cmd[0] == "systemctl" and len(cmd) > 1 and cmd[1] == "is-active":
                return subprocess.CompletedProcess(cmd, self.active_rc, stdout="active\n", stderr="")
            if cmd[0] != "systemctl":
                return subprocess.CompletedProcess(
                    cmd, self.xray_rc, stdout="", stderr="xray config error" if self.xray_rc else "",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        self.fake_run = fake_run

    def run_rotate(self, extra_args: list[str]) -> tuple[int, str]:
        out, err = StringIO(), StringIO()
        argv = ["--config", str(self.cfg_path)] + extra_args
        with (
            patch.object(rotate.shutil, "which", return_value="/usr/local/bin/xray"),
            patch.object(rotate.subprocess, "run", side_effect=self.fake_run),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = rotate.main(argv)
        return rc, out.getvalue() + err.getvalue()

    def assert_no_temp_leftovers(self) -> None:
        leftovers = [p.name for p in self.dir.iterdir() if p.name.startswith(".xray-cfg-")]
        self.assertEqual(leftovers, [])

    def test_dry_run_validates_but_never_writes_or_restarts(self) -> None:
        before = self.cfg_path.read_bytes()
        rc, _ = self.run_rotate(["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.cfg_path.read_bytes(), before)
        self.assertFalse(list(self.dir.glob("config.json.bak-*")))
        self.assertFalse(any(c[:2] == ["systemctl", "restart"] for c in self.calls))
        self.assertTrue(any("run" in c and "-test" in c for c in self.calls if c[0] != "systemctl"))
        self.assert_no_temp_leftovers()

    def test_real_rotation_rotates_uuids_and_shortids_preserving_everything_else(self) -> None:
        before = self.cfg_path.read_bytes()
        old_short_ids = set(self.original["inbounds"][0]["streamSettings"]["realitySettings"]["shortIds"])
        rc, out = self.run_rotate(["--no-restart"])
        self.assertEqual(rc, 0, out)

        updated = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        new_text = json.dumps(updated)
        self.assertNotIn(OLD_UUID_1, new_text)
        self.assertNotIn(OLD_UUID_2, new_text)

        inb0 = updated["inbounds"][0]
        clients = inb0["settings"]["clients"]
        new_uuids = [c["id"] for c in clients]
        for uid in new_uuids:
            uuid.UUID(uid)
            self.assertIn(uid, out)
        self.assertEqual(len(set(new_uuids)), 2)
        self.assertEqual(clients[0]["email"], "alice@example.test")
        self.assertEqual(clients[1]["email"], "bob@example.test")
        self.assertEqual(clients[0]["level"], 0)
        self.assertEqual(inb0["settings"]["decryption"], "none")

        reality = inb0["streamSettings"]["realitySettings"]
        self.assertEqual(len(reality["shortIds"]), 2)
        for sid in reality["shortIds"]:
            self.assertRegex(sid, r"^[0-9a-f]{8}$")
            self.assertNotIn(sid, old_short_ids)
        self.assertEqual(reality["privateKey"], "KEEP_PRIVATE_KEY_UNCHANGED")
        # Без --rotate-path path не меняется
        self.assertEqual(inb0["streamSettings"]["xhttpSettings"]["path"], "/api/v2/oldrandom")
        # Non-VLESS inbound, routing и outbounds сохраняются один в один
        self.assertEqual(updated["inbounds"][1], self.original["inbounds"][1])
        self.assertEqual(updated["outbounds"], self.original["outbounds"])
        self.assertEqual(updated["routing"], self.original["routing"])

        self.assertEqual(stat.S_IMODE(self.cfg_path.stat().st_mode), 0o640)
        backups = list(self.dir.glob("config.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        self.assertEqual(backups[0].read_bytes(), before)
        self.assertFalse(any(c[:2] == ["systemctl", "restart"] for c in self.calls))
        self.assert_no_temp_leftovers()

    def test_rotate_path_flag_rotates_last_segment(self) -> None:
        rc, out = self.run_rotate(["--rotate-path", "--no-restart"])
        self.assertEqual(rc, 0, out)
        updated = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        new_path = updated["inbounds"][0]["streamSettings"]["xhttpSettings"]["path"]
        self.assertTrue(new_path.startswith("/api/v2/"))
        self.assertNotEqual(new_path, "/api/v2/oldrandom")
        self.assertRegex(new_path, r"^/api/v2/[0-9a-f]{16}$")

    def test_validation_failure_aborts_without_overwrite_backup_or_restart(self) -> None:
        self.xray_rc = 1
        before = self.cfg_path.read_bytes()
        rc, err = self.run_rotate([])
        self.assertNotEqual(rc, 0)
        self.assertIn("xray", err.lower())
        self.assertEqual(self.cfg_path.read_bytes(), before)
        self.assertFalse(list(self.dir.glob("config.json.bak-*")))
        self.assertFalse(any(c[:2] == ["systemctl", "restart"] for c in self.calls))
        self.assert_no_temp_leftovers()

    def test_restart_service_and_active_check(self) -> None:
        rc, out = self.run_rotate([])
        self.assertEqual(rc, 0, out)
        restart_calls = [c for c in self.calls if c[:2] == ["systemctl", "restart"]]
        self.assertEqual(restart_calls, [["systemctl", "restart", "xray"]])
        active_calls = [c for c in self.calls if c[:2] == ["systemctl", "is-active"]]
        self.assertEqual(active_calls, [["systemctl", "is-active", "xray"]])

        # is-active вернул не-active — скрипт сообщает об ошибке кодом != 0
        self.active_rc = 3
        rc2, _ = self.run_rotate([])
        self.assertNotEqual(rc2, 0)

    def test_client_config_update_matches_server_values_and_preserves_fields(self) -> None:
        client_path = self.dir / "client.json"
        client_cfg = client_fixture()
        client_path.write_text(json.dumps(client_cfg, indent=2), encoding="utf-8")
        os.chmod(client_path, 0o640)
        server_new_uuid = "33333333-3333-3333-3333-333333333333"

        out = StringIO()
        with (
            patch.object(rotate, "DEFAULT_SERVER_CONFIG", str(self.dir / "no-server-config.json")),
            patch.object(rotate.shutil, "which", return_value="/usr/local/bin/xray"),
            patch.object(rotate.subprocess, "run", side_effect=self.fake_run),
            redirect_stdout(out),
            redirect_stderr(StringIO()),
        ):
            rc = rotate.main([
                "--client-config", str(client_path),
                "--uuid", server_new_uuid,
                "--short-id", "deadbeef",
                "--path", "/api/v2/newfromserver",
            ])
        self.assertEqual(rc, 0)
        updated = json.loads(client_path.read_text(encoding="utf-8"))
        self.assertNotIn(OLD_UUID_1, json.dumps(updated))
        user = updated["outbounds"][0]["settings"]["vnext"][0]["users"][0]
        self.assertEqual(user["id"], server_new_uuid)
        self.assertEqual(user["encryption"], "none")

        stream = updated["outbounds"][0]["streamSettings"]
        self.assertEqual(stream["realitySettings"]["shortId"], "deadbeef")
        self.assertEqual(stream["realitySettings"]["password"], "REPLACE_WITH_REALITY_PUBLIC_KEY")
        old_reality = client_cfg["outbounds"][0]["streamSettings"]["realitySettings"]
        self.assertEqual(stream["realitySettings"]["serverName"], old_reality["serverName"])
        self.assertEqual(stream["xhttpSettings"]["path"], "/api/v2/newfromserver")
        self.assertEqual(updated["inbounds"], client_cfg["inbounds"])
        self.assertEqual(stat.S_IMODE(client_path.stat().st_mode), 0o640)
        restart_services = [c for c in self.calls if c[:2] == ["systemctl", "restart"]]
        self.assertEqual(restart_services, [["systemctl", "restart", "xray-client"]])


class WorkflowAndConfigSecurityTests(unittest.TestCase):
    def test_actions_pinned_to_verified_40_char_shas(self) -> None:
        for rel in (".github/workflows/ci.yml", ".github/workflows/deploy.yml"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            refs = re.findall(r"uses:\s+actions/(?:checkout|setup-python)@(\S+)", text)
            self.assertGreaterEqual(len(refs), 2, rel)
            for ref in refs:
                self.assertRegex(ref, r"^[0-9a-f]{40}$")
            self.assertIn(f"actions/checkout@{CHECKOUT_SHA} # v7.0.1", text)
            self.assertIn(f"actions/setup-python@{SETUP_PYTHON_SHA} # v7.1.0", text)

    def test_deploy_workflow_guards(self) -> None:
        dep = (ROOT / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertNotIn("ssh-keyscan", dep)
        self.assertIn("merge-base --is-ancestor", dep)
        self.assertIn("fetch-depth: 0", dep)
        self.assertIn("umask 077", dep)
        self.assertLess(dep.index("umask 077"), dep.index("> ~/.ssh/deploy_key"))
        self.assertIn("StrictHostKeyChecking=yes", dep)
        self.assertIn('if [ -z "$KNOWN_HOSTS" ]', dep)
        self.assertIn("DEPLOY_REF=$DEPLOY_SHA", dep)
        self.assertIn("permissions:\n  contents: read", dep)
        self.assertIn("environment: production", dep)
        # verify checkout совпадает с ref, который проверяется и деплоится
        self.assertEqual(dep.count("${{ github.event.inputs.ref || github.sha }}"), 3)

        ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("pull_request:", ci)
        self.assertIn("permissions:\n  contents: read", ci)

    def test_requirements_pinned_and_lock_used(self) -> None:
        req = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(req, ["aiogram==3.34.0", "aiohttp-socks==0.12.0"])
        lock_lines = (ROOT / "requirements-lock.txt").read_text(encoding="utf-8").splitlines()
        self.assertTrue(lock_lines)
        self.assertEqual(lock_lines, sorted(lock_lines, key=str.lower))
        for line in lock_lines:
            self.assertIn("==", line)
        self.assertIn("aiogram==3.34.0", lock_lines)
        self.assertIn("aiohttp_socks==0.12.0", lock_lines)

        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY requirements.txt requirements-lock.txt ./", dockerfile)
        self.assertIn("pip install --no-cache-dir -r requirements-lock.txt", dockerfile)
        self.assertIn("chown -R root:root /app", dockerfile)
        self.assertNotIn("10001:10001 /app", dockerfile)
        self.assertIn("chmod 0700 /data", dockerfile)

    def test_host_scripts_and_units_root_ownership_model(self) -> None:
        for name in ("install.sh", "update.sh"):
            script = (ROOT / "deploy" / name).read_text(encoding="utf-8")
            self.assertIn('chown -R root:root "$APP_DIR"', script)
            self.assertNotIn('chown -R mediabot:mediabot "$APP_DIR"\n', script)
            self.assertIn('DATA_DIR="$APP_DIR/data"', script)
            self.assertIn("HEARTBEAT_FILE", script)
            self.assertIn("chmod 640", script)
            self.assertNotIn("\nsource ", script)
            self.assertNotIn("\n. ", script)
            self.assertIn("requirements-lock.txt", script)

        bot_unit = (ROOT / "deploy/media-bot.service").read_text(encoding="utf-8")
        self.assertIn("ReadWritePaths=/opt/media_bot/data\n", bot_unit)
        self.assertNotIn("\nReadWritePaths=/opt/media_bot\n", bot_unit)
        self.assertIn("UMask=0077", bot_unit)
        self.assertIn("Group=mediabot", bot_unit)

        for name in ("watchdog.service", "telegram-ip.service", "media-bot-backup.service"):
            unit = (ROOT / "deploy" / name).read_text(encoding="utf-8")
            self.assertIn("UMask=0077", unit)
        for name in ("watchdog.service", "telegram-ip.service"):
            unit = (ROOT / "deploy" / name).read_text(encoding="utf-8")
            self.assertIn("NoNewPrivileges=yes", unit)

        backup_svc = (ROOT / "deploy/media-bot-backup.service").read_text(encoding="utf-8")
        self.assertIn("DB_PATH=/opt/media_bot/data/media_bot.db", backup_svc)

        watchdog_src = (ROOT / "deploy/watchdog.py").read_text(encoding="utf-8")
        self.assertIn("/opt/media_bot/data/heartbeat", watchdog_src)
        tg_src = (ROOT / "deploy/telegram_ip.py").read_text(encoding="utf-8")
        self.assertIn('"-K", "-"', tg_src)

    def test_all_deploy_shell_scripts_pass_bash_n(self) -> None:
        scripts = list((ROOT / "deploy").glob("*.sh")) + list((ROOT / "deploy/xray").glob("*.sh"))
        self.assertGreaterEqual(len(scripts), 4)
        for script in scripts:
            proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{script}: {proc.stderr}")

    def test_xray_example_has_only_placeholders(self) -> None:
        text = (ROOT / "deploy/xray/config.json.example").read_text(encoding="utf-8")
        self.assertIn("00000000-0000-0000-0000-000000000000", text)
        self.assertIn("REPLACE_WITH_REALITY_PUBLIC_KEY", text)
        self.assertNotIn(OLD_UUID_1, text)


class UpdateScriptMigrationTests(unittest.TestCase):
    def test_legacy_db_migrated_and_env_updated_idempotently_without_sourcing(self) -> None:
        import sqlite3
        import time

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            app = base / "app dir"
            (app / "data").mkdir(parents=True)
            (app / ".venv" / "bin").mkdir(parents=True)
            legacy_db = app / "media_bot.db"
            conn = sqlite3.connect(legacy_db)
            conn.execute("CREATE TABLE answers (val TEXT)")
            conn.execute("INSERT INTO answers VALUES ('legacy_answer')")
            conn.commit()
            conn.close()
            (app / "heartbeat").write_text("legacy", encoding="utf-8")
            (app / ".env").write_text(
                'BOT_TOKEN="123456:tok with space"\nADMINS=11,22\nPROXY_URL=\'http://127.0.0.1:1081\'\n'
                "DB_PATH=media_bot.db\nHEARTBEAT_FILE=/opt/media_bot/heartbeat\n",
                encoding="utf-8",
            )
            (app / "requirements-lock.txt").write_text("", encoding="utf-8")
            (app / "deploy").mkdir()
            (app / "deploy" / "media-bot.service").write_text(
                "[Service]\nReadWritePaths=/opt/media_bot/data\n", encoding="utf-8"
            )

            pip = app / ".venv" / "bin" / "pip"
            pip.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            pip.chmod(0o755)

            bin_dir = base / "bin"
            bin_dir.mkdir()
            for name in ("chown", "sleep"):
                p = bin_dir / name
                p.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            for name, body in {
                "git": "import sys\nsys.exit(0)\n",
                "journalctl": "import sys\nsys.exit(0)\n",
            }.items():
                p = bin_dir / name
                p.write_text(f"#!/usr/bin/env python3\n{body}", encoding="utf-8")
                p.chmod(0o755)

            hb_path = app / "data" / "heartbeat"
            git_py = (
                "import sys\n"
                "args = sys.argv[1:]\n"
                "i = 0\n"
                "while i < len(args) and args[i] == '-c':\n    i += 2\n"
                "cmd = args[i:]\n"
                "if cmd and cmd[0] == 'rev-parse':\n"
                "    print('abc1234' if '--short' in cmd else '2' * 40)\n"
            )
            (bin_dir / "git").write_text(f"#!/usr/bin/env python3\n{git_py}", encoding="utf-8")

            systemctl_py = (
                f"import pathlib, sys, time\n"
                f"p = pathlib.Path({str(base / 'active.flag')!r})\n"
                "a = sys.argv[1]\n"
                "if a == 'stop': p.write_text('0')\n"
                f"elif a == 'start':\n"
                "    p.write_text('1')\n"
                f"    pathlib.Path({str(hb_path)!r}).write_text(str(time.time()))\n"
                "elif a == 'is-active': sys.exit(0 if (p.exists() and p.read_text() == '1') else 3)\n"
            )
            p_sc = bin_dir / "systemctl"
            p_sc.write_text(f"#!/usr/bin/env python3\n{systemctl_py}", encoding="utf-8")
            p_sc.chmod(0o755)
            for name in ("chown", "sleep"):
                (bin_dir / name).chmod(0o755)

            env = dict(os.environ)
            for key in ("DB_PATH", "DB_FILE", "HEARTBEAT_FILE"):
                env.pop(key, None)
            env.update({
                "PATH": str(bin_dir) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
                "APP_DIR": str(app),
                "BACKUP_DIR": str(base / "backups"),
                "UNIT_DIR": str(base / "units"),
                "DEPLOY_REF": "main",
            })
            script = str(ROOT / "deploy/update.sh")
            for _ in range(2):
                proc = subprocess.run(["bash", script], env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            self.assertFalse(legacy_db.exists())
            new_db = app / "data" / "media_bot.db"
            check = sqlite3.connect(new_db)
            vals = [r[0] for r in check.execute("SELECT val FROM answers")]
            check.close()
            self.assertEqual(vals, ["legacy_answer"])
            self.assertTrue(hb_path.exists())
            self.assertAlmostEqual(hb_path.stat().st_mtime, time.time(), delta=60)

            env_text = (app / ".env").read_text(encoding="utf-8")
            self.assertIn('BOT_TOKEN="123456:tok with space"', env_text)
            self.assertIn("ADMINS=11,22", env_text)
            self.assertIn("PROXY_URL='http://127.0.0.1:1081'", env_text)
            self.assertEqual(env_text.count("DB_PATH="), 1)
            self.assertEqual(env_text.count("HEARTBEAT_FILE="), 1)
            self.assertTrue((base / "units" / "media-bot.service").exists())
            self.assertIn(f"DB_PATH={app}/data/media_bot.db\n", env_text)
            self.assertIn(f"HEARTBEAT_FILE={app}/data/heartbeat\n", env_text)
            self.assertEqual(stat.S_IMODE((app / ".env").stat().st_mode), 0o640)
    def test_first_migration_rollback_restores_legacy_db_and_env(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            app = base / "app"
            (app / "data").mkdir(parents=True)
            (app / ".venv" / "bin").mkdir(parents=True)
            legacy_db = app / "media_bot.db"
            conn = sqlite3.connect(legacy_db)
            conn.execute("CREATE TABLE answers (val TEXT)")
            conn.execute("INSERT INTO answers VALUES ('legacy_answer')")
            conn.commit()
            conn.close()
            original_env = "BOT_TOKEN=tok\nDB_PATH=media_bot.db\nHEARTBEAT_FILE=/opt/media_bot/heartbeat\n"
            (app / ".env").write_text(original_env, encoding="utf-8")
            (app / "requirements-lock.txt").write_text("", encoding="utf-8")

            pip = app / ".venv" / "bin" / "pip"
            pip.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            pip.chmod(0o755)

            bin_dir = base / "bin"
            bin_dir.mkdir()
            for name in ("chown", "sleep"):
                p = bin_dir / name
                p.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            for name in ("git", "journalctl"):
                p = bin_dir / name
                body = (
                    "import sys\n"
                    "args = [a for a in sys.argv[1:] if a not in ('-c',) ]\n"
                    "if 'rev-parse' in sys.argv[1:]:\n    print('2' * 40)\n"
                )
                p.write_text(f"#!/usr/bin/env python3\n{body}", encoding="utf-8")
                p.chmod(0o755)
            sc = bin_dir / "systemctl"
            sc.write_text(
                f"#!/usr/bin/env python3\nimport pathlib, sys\n"
                f"p = pathlib.Path({str(base / 'active.flag')!r})\n"
                "if sys.argv[1] == 'stop': p.write_text('0')\n"
                "elif sys.argv[1] == 'start': p.write_text('1')\n"
                "elif sys.argv[1] == 'is-active': sys.exit(0 if p.exists() and p.read_text() == '1' else 3)\n",
                encoding="utf-8",
            )
            sc.chmod(0o755)

            env = dict(os.environ)
            for key in ("DB_PATH", "DB_FILE", "HEARTBEAT_FILE"):
                env.pop(key, None)
            env.update({
                "PATH": str(bin_dir) + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
                "APP_DIR": str(app),
                "BACKUP_DIR": str(base / "backups"),
                "UNIT_DIR": str(base / "units"),
                "DEPLOY_REF": "main",
            })
            proc = subprocess.run(
                ["bash", str(ROOT / "deploy/update.sh")],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertTrue(legacy_db.exists(), "legacy DB должна вернуться на прежнее место при откате")
            check = sqlite3.connect(legacy_db)
            vals = [r[0] for r in check.execute("SELECT val FROM answers")]
            check.close()
            self.assertEqual(vals, ["legacy_answer"])
            self.assertFalse((app / "data" / "media_bot.db").exists(), "в data/ не должна остаться осиротевшая БД")
            self.assertEqual((app / ".env").read_text(encoding="utf-8"), original_env)
            self.assertEqual(stat.S_IMODE((app / ".env").stat().st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
