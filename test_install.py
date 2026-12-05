"""install.py 一键部署向导的离线测试(无网络、无交互)。

跑法: python -m unittest test_install -v
"""

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

import install


class TestValidators(unittest.TestCase):
    def test_api_id_ok(self):
        self.assertEqual(install.validate_api_id("1234567"), 1234567)
        self.assertEqual(install.validate_api_id(" 42 "), 42)

    def test_api_id_bad(self):
        for bad in ("", "abc", "12a3", "-5", "0"):
            with self.assertRaises(install.WizardError):
                install.validate_api_id(bad)

    def test_api_hash_ok(self):
        h = "0123456789abcdef0123456789abcdef"
        self.assertEqual(install.validate_api_hash(h), h)
        self.assertEqual(install.validate_api_hash(" " + h.upper() + " "), h.upper())

    def test_api_hash_bad(self):
        for bad in ("", "short", "g" * 32, "0" * 31):
            with self.assertRaises(install.WizardError):
                install.validate_api_hash(bad)

    def test_bot_token_ok(self):
        t = "123456789:AAEabcdefghijklmnopqrstuvwxyz0123456789_-AB"
        self.assertEqual(install.validate_bot_token(t), t)
        self.assertEqual(install.bot_id_from_token(t), 123456789)

    def test_bot_token_bad(self):
        for bad in ("", "no-colon-here", "123:short", "abc:" + "A" * 35):
            with self.assertRaises(install.WizardError):
                install.validate_bot_token(bad)

    def test_python_version_ok(self):
        self.assertTrue(install.python_version_ok((3, 10, 0)))
        self.assertTrue(install.python_version_ok((3, 12, 1)))
        self.assertFalse(install.python_version_ok((3, 9, 9)))

    def test_parse_yes_no(self):
        self.assertTrue(install.parse_yes_no("y"))
        self.assertTrue(install.parse_yes_no("YES"))
        self.assertFalse(install.parse_yes_no("n"))
        self.assertFalse(install.parse_yes_no(""))
        self.assertTrue(install.parse_yes_no("", default=True))
        self.assertFalse(install.parse_yes_no("随便", default=False))


class TestConfigBuilding(unittest.TestCase):
    def test_build_tg_api(self):
        self.assertEqual(install.build_tg_api(123, "abc"),
                         {"api_id": 123, "api_hash": "abc"})

    def test_relay_config_defaults_single_account(self):
        cfg = install.build_relay_config(-1001234567890, 999, "my_bot")
        self.assertEqual(cfg["group_id"], -1001234567890)
        self.assertEqual(cfg["bot_id"], 999)
        self.assertEqual(cfg["bot_username"], "my_bot")
        self.assertEqual(cfg["mibot_config"], "tg-api.json")
        self.assertIsNone(cfg["handoff_group_id"])
        # 新开关仓库默认值
        self.assertIs(cfg["anti_recall"], False)
        self.assertIs(cfg["presence_pause"], False)
        self.assertIs(cfg["mirror_auto_read"], False)
        # 单账号默认:只有 main 且 enabled
        self.assertEqual(cfg["accounts"],
                         [{"tag": "main", "session": "relay", "enabled": True}])

    def test_relay_config_with_extra_account(self):
        extra = install.build_account_entry("alt", "relay2", -1009999999999)
        cfg = install.build_relay_config(-1001234567890, 999, "my_bot", [extra])
        self.assertEqual(len(cfg["accounts"]), 2)
        alt = cfg["accounts"][1]
        self.assertEqual(alt["tag"], "alt")
        self.assertEqual(alt["session"], "relay2")
        self.assertEqual(alt["group_id"], -1009999999999)
        self.assertIs(alt["enabled"], True)
        self.assertIs(alt["mirror"], True)
        self.assertEqual(alt["presence_window_min"], 10)
        self.assertEqual(alt["presence_poll_sec"], 60)
        self.assertIs(alt["mirror_backfill"], False)

    def test_relay_config_json_serializable(self):
        cfg = install.build_relay_config(-1001234567890, 999, "my_bot")
        self.assertEqual(json.loads(json.dumps(cfg))["group_id"], -1001234567890)


class TestFileWriting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_write_secret_file_0600(self):
        path = os.path.join(self.tmp.name, "tg-api.json")
        content = json.dumps(install.build_tg_api(1, "x" * 32))
        install.write_secret_file(path, content)
        self.assertEqual(self._mode(path), 0o600)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["api_id"], 1)

    def test_write_secret_file_tightens_existing(self):
        path = os.path.join(self.tmp.name, "bot-token.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("old")
        os.chmod(path, 0o644)
        install.write_secret_file(path, "new\n")
        self.assertEqual(self._mode(path), 0o600)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "new\n")

    def test_backup_if_exists(self):
        path = os.path.join(self.tmp.name, "relay.json")
        self.assertIsNone(install.backup_if_exists(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write("original")
        bak = install.backup_if_exists(path, now=datetime(2026, 12, 5, 23, 59, 58))
        self.assertEqual(bak, path + ".bak-20261205235958")
        with open(bak, encoding="utf-8") as f:
            self.assertEqual(f.read(), "original")


class TestSystemdUnit(unittest.TestCase):
    def test_render_from_template(self):
        template = ("[Service]\nWorkingDirectory=/path/to/tg-pm-relay\n"
                    "ExecStart=/path/to/tg-pm-relay/venv/bin/python relay3.py\n")
        out = install.render_systemd_unit("/home/u/tg-pm-relay",
                                          "/home/u/tg-pm-relay/venv/bin/python",
                                          template)
        self.assertIn("WorkingDirectory=/home/u/tg-pm-relay", out)
        self.assertIn("ExecStart=/home/u/tg-pm-relay/venv/bin/python relay3.py", out)
        self.assertNotIn("/path/to", out)

    def test_render_builtin(self):
        out = install.render_systemd_unit("/srv/relay", "/usr/bin/python3")
        self.assertIn("WorkingDirectory=/srv/relay", out)
        self.assertIn("ExecStart=/usr/bin/python3 relay3.py", out)
        self.assertIn("WantedBy=multi-user.target", out)


class TestVerifyBotToken(unittest.TestCase):
    def _opener(self, payload):
        def fake_open(req, timeout=None):
            return io.BytesIO(json.dumps(payload).encode("utf-8"))
        return fake_open

    def test_ok(self):
        opener = self._opener({"ok": True,
                               "result": {"id": 424242, "username": "my_bot"}})
        self.assertEqual(install.verify_bot_token("1:x", opener=opener),
                         (424242, "my_bot"))

    def test_not_ok(self):
        opener = self._opener({"ok": False, "description": "Unauthorized"})
        with self.assertRaises(install.WizardError):
            install.verify_bot_token("1:x", opener=opener)

    def test_network_error(self):
        def boom(req, timeout=None):
            raise OSError("network unreachable")
        with self.assertRaises(install.WizardError):
            install.verify_bot_token("1:x", opener=boom)


class TestDryRunAndHelp(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, os.path.join(install.BASE, "install.py"), *args],
            capture_output=True, text=True, timeout=30)

    def test_dry_run(self):
        before = set(os.listdir(install.BASE))
        r = self._run("--dry-run")
        after = set(os.listdir(install.BASE))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[dry-run]", r.stdout)
        self.assertIn("relay.json", r.stdout)
        self.assertIn("systemd", r.stdout)
        self.assertEqual(before, after, "dry-run 不应新增任何文件")

    def test_help(self):
        r = self._run("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--dry-run", r.stdout)


if __name__ == "__main__":
    unittest.main()
