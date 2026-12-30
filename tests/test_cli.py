"""Human CLI output tests."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from session_mail import cli, store


class StatusLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = store.DB
        store.DB = os.path.join(self.tmp.name, "mail.db")
        self.con = store.connect()

    def tearDown(self):
        self.con.close()
        store.DB = self.prev_db
        self.tmp.cleanup()

    def _status(self) -> list[str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._cmd_status(self.con)
        return out.getvalue().splitlines()

    def test_long_role_name_and_model_keep_columns_apart(self):
        store.register(self.con, "claude:a", "carbon-data", "first", role="Data and Gate Linter",
                       repo="circuit-model", branch="wave9-3-unified-base")
        store.register(self.con, "claude:b", "jo", "second", role="Auditor")
        store.set_state(self.con, "carbon-data", "idle", model="gemini-4-carbon-high")
        store.set_state(self.con, "jo", "busy", model="claude-opus-5-5")

        rows = {line.split()[0]: line for line in self._status()[1:]}
        long_row, short_row = rows["carbon-data"], rows["jo"]
        # Overflowing cells used to run straight into the next column.
        self.assertIn("(Data and Gate Linter)  Gemini 4 Carbon High", long_row)
        # Every column starts at the same offset on both rows.
        for left, right in (("Gemini 4 Carbon High", "Opus 5.5"), ("Idle", "Working"),
                            ("first", "second")):
            self.assertEqual(long_row.index(left), short_row.index(right), (left, right))

    def test_empty_mailbox(self):
        self.assertEqual(self._status(), ["Wake-ups are on", "Nobody is registered."])


if __name__ == "__main__":
    unittest.main()
