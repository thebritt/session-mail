"""Cross-platform adapter rendering, installer, and doctor tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from session_mail import installer, store


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = store.DB
        store.DB = os.path.join(self.tmp.name, "mail.db")

    def tearDown(self):
        store.DB = self.prev_db
        self.tmp.cleanup()

    def _assert_no_tokens(self, files: dict[str, str]):
        for name, body in files.items():
            self.assertNotIn("{{", body, f"Unrendered token in {name}")
            if name.endswith(".json"):
                json.loads(body)  # must be valid JSON

    def test_render_all_platforms(self):
        # macOS / Linux native
        c_posix = installer.render_claude_files(["/usr/local/bin/session-mail"], target_os="macos")
        a_posix = installer.render_antigravity_files(["/usr/local/bin/session-mail"], target_os="macos")
        self._assert_no_tokens(c_posix)
        self._assert_no_tokens(a_posix)
        self.assertIn("sidecars/session_mail_wake/wake.sh", a_posix)
        self.assertNotIn("MSYS_NO_PATHCONV", c_posix["hooks/hooks.json"])
        self.assertIn('"displayName": "Session Mail"', a_posix["plugin.json"])
        self.assertIn('"logo": "assets/logo.svg"', a_posix["plugin.json"])
        self.assertIn("<svg", a_posix["assets/logo.svg"])
        self.assertNotIn("agent-mail", c_posix["hooks/hooks.json"])
        self.assertNotIn("agent.mail", a_posix["hooks.json"])

        # Native Windows
        c_win = installer.render_claude_files([r"C:\Tools\session-mail.exe"], target_os="windows")
        a_win = installer.render_antigravity_files([r"C:\Tools\session-mail.exe"], target_os="windows")
        self._assert_no_tokens(c_win)
        self._assert_no_tokens(a_win)
        self.assertIn("sidecars/session_mail_wake/wake.ps1", a_win)

        # Windows apps + WSL backend
        wsl_cmd = ["wsl.exe", "-d", "Ubuntu-24.04", "--", "/home/alice/.local/bin/session-mail"]
        c_wsl = installer.render_claude_files(wsl_cmd, target_os="windows", wsl_distro="Ubuntu-24.04")
        a_wsl = installer.render_antigravity_files(wsl_cmd, target_os="windows", wsl_distro="Ubuntu-24.04")
        self._assert_no_tokens(c_wsl)
        self._assert_no_tokens(a_wsl)
        self.assertIn("MSYS_NO_PATHCONV=1", c_wsl["hooks/hooks.json"])
        self.assertIn("wsl.exe", a_wsl["sidecars/session_mail_wake/wake.ps1"])

    def test_install_dry_run_and_write(self):
        c_dir = os.path.join(self.tmp.name, "claude-plugin")
        a_dir = os.path.join(self.tmp.name, "agy-plugin")

        dry = installer.install(
            claude=True, antigravity=True, generic=True, app="cursor",
            claude_dir=c_dir, antigravity_dir=a_dir, cmd_override=["session-mail"], dry_run=True,
        )
        self.assertTrue(any("[dry-run]" in line for line in dry))
        self.assertFalse(os.path.exists(c_dir))
        self.assertFalse(os.path.exists(a_dir))

        real = installer.install(
            claude=True, antigravity=True, generic=True, app="cursor",
            claude_dir=c_dir, antigravity_dir=a_dir, cmd_override=["session-mail"], dry_run=False,
        )
        self.assertTrue(os.path.isfile(os.path.join(c_dir, ".mcp.json")))
        self.assertTrue(os.path.isfile(os.path.join(c_dir, "hooks", "register.tsx")))
        self.assertTrue(os.path.isfile(os.path.join(a_dir, "plugin.json")))
        self.assertTrue(os.path.isfile(os.path.join(a_dir, "hooks.json")))
        self.assertIn('"cursor"', "\n".join(real))

    def test_doctor_runs_cleanly(self):
        lines = installer.doctor()
        text = "\n".join(lines)
        self.assertIn("session-mail", text)
        self.assertIn(f"schema v{store.SCHEMA_VERSION}", text)
        self.assertIn("journal=wal", text)

    @unittest.skipUnless(shutil.which("sh") and shutil.which("false"), "needs a POSIX sh")
    def test_wake_sh_backs_off_when_mailbox_command_fails(self):
        # A failing session-mail must hit the "not reachable" branch (and sleep), not spin.
        files = installer.render_antigravity_files(["false"], target_os="linux")
        root = os.path.join(self.tmp.name, "agy")
        installer._write_tree(root, files)
        script = os.path.join(root, "sidecars", "session_mail_wake", "wake.sh")
        env = {**os.environ, "ANTIGRAVITY_EXECUTABLE_DATA_DIR": self.tmp.name}
        proc = subprocess.Popen(["sh", script], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log = os.path.join(self.tmp.name, "session-mail-wake.log")
        try:
            deadline = time.time() + 10
            text = ""
            while time.time() < deadline and "not reachable" not in text:
                time.sleep(0.2)
                if os.path.exists(log):
                    with open(log, encoding="utf-8") as f:
                        text = f.read()
        finally:
            proc.kill()
            proc.wait()
        self.assertIn("mailbox not reachable, exit 1", text)


if __name__ == "__main__":
    unittest.main()
