"""Core mailbox, migration, wake-up, panel, and concurrency tests."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from session_mail import server, store

A, B, G = "claude:aaa", "claude:bbb", "antigravity:ggg"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "mail.db")
        self.prev_db = store.DB
        store.DB = self.db
        self.con = store.connect()
        for s, n in ((A, "jessie"), (B, "paul"), (G, "gemini")):
            store.register(self.con, s, n)

    def tearDown(self):
        self.con.close()
        store.DB = self.prev_db
        self.tmp.cleanup()

    def send(self, s=A, to="gemini", **k):
        return store.send(self.con, s, to, k.pop("subject", "Hi"), k.pop("body", "text"), **k)

    def bad(self, words, f, *a, **k):
        with self.assertRaisesRegex(store.MailError, words):
            f(*a, **k)

    def test_names_and_registration(self):
        self.bad("another session", store.register, self.con, B, "gemini")
        for n in ("all", "user", "x", "Bad name", ""):
            self.bad("2 to 24", store.register, self.con, A, n)
        store.register(self.con, A, "jess")
        self.assertEqual(store.agent_for(self.con, A)["name"], "jess")
        self.bad("isn't registered", self.send, "claude:zzz")

    def test_key_reclaim_and_fork_protection(self):
        key, new = store.key_for(self.con, "gemini"), "antigravity:new"
        self.assertRegex(key, r"^sm-[0-9a-f]{12}$")
        self.send(needs_reply=True)
        self.bad("isn't the key", store.register, self.con, new, "gemini", "", "sm-000000000000")
        self.bad("session-mail key gemini", store.register, self.con, new, "gemini")
        self.assertEqual(store.register(self.con, new, "gemini", key=key), "gemini")
        self.assertEqual(len(store.read(self.con, new)), 1)
        self.bad("isn't registered", store.read, self.con, G)
        self.assertEqual(store.key_for(self.con, "gemini"), key)

        pkey = store.key_for(self.con, "paul")
        store.set_state(self.con, "paul", "idle")
        self.bad("still running", store.register, self.con, "claude:fork", "paul", "", pkey)
        store.set_state(self.con, "paul", "ended")
        store.register(self.con, "claude:fork", "paul", key=pkey)

    def test_host_id_follows_rewind(self):
        store.find(self.con, A, "local_1")
        self.assertEqual(store.find(self.con, "claude:rewound", "local_1")["name"], "jessie")
        self.assertIsNone(store.agent_for(self.con, A))
        self.assertIsNone(store.find(self.con, "claude:fork", "local_2"))
        self.assertIsNone(store.find(self.con, "claude:terminal", ""))

    def test_legacy_v1_agent_mail_db_upgrades_cleanly(self):
        old_path = os.path.join(self.tmp.name, "legacy.db")
        old = sqlite3.connect(old_path)
        old.executescript(
            """
            CREATE TABLE agents(
              name TEXT PRIMARY KEY, app TEXT NOT NULL, session TEXT NOT NULL UNIQUE,
              about TEXT NOT NULL DEFAULT '', registered_at REAL NOT NULL, last_seen REAL NOT NULL,
              waiter TEXT, key TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE messages(
              id INTEGER PRIMARY KEY, thread INTEGER, reply_to INTEGER, sender TEXT NOT NULL,
              sender_app TEXT NOT NULL, sender_session TEXT NOT NULL, sent_to TEXT NOT NULL,
              subject TEXT NOT NULL, body TEXT NOT NULL, needs_reply INTEGER NOT NULL, sent_at REAL NOT NULL
            );
            CREATE TABLE deliveries(
              message INTEGER NOT NULL, recipient TEXT NOT NULL,
              woken_at REAL, wakes INTEGER NOT NULL DEFAULT 0, read_at REAL,
              PRIMARY KEY(message, recipient)
            );
            CREATE TABLE wakes(agent TEXT NOT NULL, thread INTEGER NOT NULL, at REAL NOT NULL);
            CREATE TABLE allowed(thread INTEGER PRIMARY KEY, at REAL NOT NULL);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        old.execute(
            "INSERT INTO agents VALUES('paul','claude','claude:x','old work',1,1,NULL,'am-deadbeef1234')"
        )
        old.execute(
            "INSERT INTO messages VALUES(1,1,NULL,'paul','claude','claude:x','gemini','S','Body',0,1)"
        )
        old.commit()
        old.close()

        con = store.connect(old_path)
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_VERSION)
            # Existing am- key and message preserved
            self.assertEqual(store.key_for(con, "paul"), "am-deadbeef1234")
            row = con.execute("SELECT * FROM agents WHERE name='paul'").fetchone()
            self.assertEqual((row["repo"], row["branch"], row["worktree"], row["role"]), ("", "", "", ""))
            msg = con.execute("SELECT * FROM messages WHERE id=1").fetchone()
            self.assertEqual(msg["ref"], "")
            # Locks table works on upgraded DB
            store.acquire_lock(con, "claude:x", "file:README.md", "editing")
            self.assertEqual(len(store.list_locks(con)), 1)
        finally:
            con.close()

    def test_send_read_reply_ref_and_search(self):
        r = self.send(body="Check row 7 — naïve ✓", ref="feat/auth @ a1b2c3d")
        got = store.read(self.con, G)
        self.assertEqual([m["body"] for m in got], ["Check row 7 — naïve ✓"])
        self.assertEqual(got[0]["ref"], "feat/auth @ a1b2c3d")
        self.assertIn("ref feat/auth @ a1b2c3d", server.show(got[0]))
        self.assertEqual(store.read(self.con, G), [])

        back = store.send(self.con, G, body="Done", reply_to=r["id"])
        self.assertEqual((back["thread"], list(back["to"])), (r["thread"], ["jessie"]))
        self.assertEqual(len(store.read(self.con, A, thread=r["thread"])), 2)
        self.assertEqual(store.read(self.con, B, thread=r["thread"]), [])
        self.bad("isn't one you", store.send, self.con, B, body="x", reply_to=r["id"])

        # Literal search includes ref
        self.send(body="100% of rows")
        self.send(body="1000 rows")
        self.assertEqual(len(store.search(self.con, "100%")), 1)
        self.assertEqual(len(store.search(self.con, "a1b2c3d")), 1)
        self.assertEqual(len(store.search(self.con, "'; DROP TABLE messages;--")), 0)

    def test_wake_budgets_retry_unclaim_pause(self):
        self.send()
        self.assertEqual(store.claim_wake(self.con, "gemini"), [])

        r = self.send(needs_reply=True)
        for expected in (1, 1, 0):
            self.assertEqual(len(store.claim_wake(self.con, "gemini")), expected)
            self.con.execute("UPDATE deliveries SET woken_at=woken_at-1000")

        # Unclaim refunds wake
        r2 = self.send(to="paul", needs_reply=True)
        store.claim_wake(self.con, "paul")
        store.unclaim(self.con, "paul", [r2["id"]])
        self.assertEqual(len(store.claim_wake(self.con, "paul")), 1)

        # Pause
        store.set_paused(self.con, True)
        self.assertIn("paused", self.send(to="paul", needs_reply=True)["to"]["paul"])
        self.assertEqual(store.claim_wake(self.con, "paul"), [])
        store.set_paused(self.con, False)
        self.assertEqual(len(store.claim_wake(self.con, "paul")), 1)

    def test_loop_stops_and_hourly_cap(self):
        r, sides, wakes = self.send(needs_reply=True), [(G, "gemini"), (A, "jessie")], 0
        for i in range(40):
            s, n = sides[i % 2]
            if not store.claim_wake(self.con, n):
                break
            wakes += 1
            store.read(self.con, s)
            r = store.send(self.con, s, body="again", reply_to=r["id"], needs_reply=True)
        self.assertEqual(wakes, store.THREAD_WAKES)
        self.assertIn("held", list(r["to"].values())[0])
        store.allow(self.con, r["thread"])
        self.assertEqual(
            len(store.claim_wake(self.con, "gemini") or store.claim_wake(self.con, "jessie")), 1
        )

        # Hourly cap across new threads
        store.register(self.con, "claude:ccc", "carl")
        got = 0
        for _ in range(30):
            self.send(to="carl", needs_reply=True)
            got += len(store.claim_wake(self.con, "carl"))
        self.assertEqual(got, store.HOURLY_WAKES)

    def test_hourly_cap_holds_within_one_claim(self):
        # 11 of 12 hourly wakes already used; 5 threads waiting must yield only 1 wake.
        now = time.time()
        for i in range(store.HOURLY_WAKES - 1):
            self.con.execute("INSERT INTO wakes VALUES('gemini',?,?)", (10_000 + i, now))
        for i in range(5):
            self.send(subject=f"t{i}", needs_reply=True)
        self.assertEqual(len(store.claim_wake(self.con, "gemini")), 1)
        used = self.con.execute(
            "SELECT COUNT(*) FROM wakes WHERE agent='gemini' AND at>?", (now - 3600,)
        ).fetchone()[0]
        self.assertEqual(used, store.HOURLY_WAKES)
        self.assertEqual(store.claim_wake(self.con, "gemini"), [])

    def test_search_is_scoped_to_the_caller(self):
        self.send(to="gemini", subject="for gemini", body="needle one")
        self.send(to="paul", subject="for paul", body="needle two")
        store.send(self.con, G, "jessie", "from gemini", "needle three")
        subjects = lambda rows: sorted(r["subject"] for r in rows)

        # Store level: viewer sees only what it sent or received (case-insensitive).
        self.assertEqual(subjects(store.search(self.con, "needle", viewer="GEMINI")),
                         ["for gemini", "from gemini"])
        self.assertEqual(subjects(store.search(self.con, "needle", viewer="paul")), ["for paul"])
        self.assertEqual(len(store.search(self.con, "needle", viewer="jessie")), 3)
        # Filters can't widen the scope.
        self.assertEqual(store.search(self.con, "needle", to="paul", viewer="gemini"), [])
        # No viewer (human CLI) still searches everything.
        self.assertEqual(len(store.search(self.con, "needle")), 3)

        # MCP tool always scopes to the calling session.
        out = server.call(self.con, "search", {"session": B, "text": "needle"})
        self.assertIn("for paul", out)
        self.assertNotIn("for gemini", out)
        self.assertNotIn("from gemini", out)
        out = server.call(self.con, "search", {"session": B, "text": "needle", "sender": "gemini"})
        self.assertEqual(out, "Nothing found.")

    def test_roles_and_validation(self):
        out = server.call(self.con, "register", {"session": A, "name": "jessie", "role": "Auditor", "about": "review"})
        self.assertIn("Role: Auditor.", out)
        # Re-registering without role preserves existing role
        store.register(self.con, A, "jessie", about="updated")
        self.assertEqual(store.agent_for(self.con, A)["role"], "Auditor")
        # Updating role replaces it
        store.register(self.con, A, "jessie", role="Coordinator")
        self.assertEqual(store.agent_for(self.con, A)["role"], "Coordinator")
        # Appears in who and panel
        self.assertIn("jessie [Coordinator]", server.call(self.con, "who", {"session": A}))
        p = next(x for x in store.panel(self.con) if x["name"] == "jessie")
        self.assertEqual(p["role"], "Coordinator")
        # Explicit '-' clears the role
        cleared = server.call(self.con, "register", {"session": A, "name": "jessie", "role": "-"})
        self.assertIn("Role cleared.", cleared)
        self.assertEqual(store.agent_for(self.con, A)["role"], "")
        # Invalid roles rejected (length, control chars, bidi/zero-width spoofing)
        self.bad("at most", store.register, self.con, A, "jessie", role="x" * 41)
        self.bad("must start with a letter", store.register, self.con, A, "jessie", role="Builder\nAuditor")
        self.bad("must start with a letter", store.register, self.con, A, "jessie", role="Admin\u202eFake")
        self.bad("must start with a letter", store.register, self.con, A, "jessie", role="123")

    def test_panel_states_and_formatting(self):
        look = lambda: {p["name"]: (p["state"], p["text"]) for p in store.panel(self.con)}
        self.assertEqual(look()["jessie"], ("off", "No status yet"))
        store.set_state(self.con, "jessie", "busy", model="claude-opus-5-6")
        self.assertEqual(look()["jessie"], ("busy", "Working"))
        store.set_state(self.con, "jessie", "waiting", "permission prompt")
        self.assertEqual(look()["jessie"], ("you", "Waiting for you: permission prompt"))
        self.assertEqual(store.panel(self.con)[0]["name"], "jessie")
        store.set_state(self.con, "jessie", "idle")
        r = self.send(needs_reply=True)
        self.assertEqual(look()["jessie"], ("other", "Waiting for gemini"))
        store.send(self.con, G, body="ok", reply_to=r["id"])
        self.assertEqual(look()["jessie"], ("idle", "Idle"))
        for a, b in (
            ("claude-opus-5-6", "Opus 5.6"),
            ("claude-haiku-4-5-20251001", "Haiku 4.5"),
            ("claude-opus-5[1m]", "Opus 5"),
            ("gemini-3.6-flash-medium", "Gemini 3.6 Flash Medium"),
            ("", ""),
        ):
            self.assertEqual(store.pretty(a), b)

    def test_concurrent_writers(self):
        env = {**os.environ, "SESSION_MAIL_DB": self.db, "PYTHONPATH": os.path.join(ROOT, "src")}
        code = (
            "from session_mail import store; import sys\n"
            "c=store.connect()\n"
            "for i in range(25):\n"
            "  store.send(c, sys.argv[1], 'gemini', 's', 'b', needs_reply=True)\n"
            "  store.claim_wake(c, 'gemini')\n"
        )
        ps = [subprocess.Popen([sys.executable, "-c", code, s], env=env) for s in (A, B, A, B)]
        self.assertEqual([p.wait(60) for p in ps], [0] * 4)
        one = lambda q: self.con.execute(q).fetchone()[0]
        self.assertEqual(one("SELECT COUNT(*) FROM messages"), 100)
        self.assertEqual(one("SELECT COUNT(*) FROM messages WHERE thread IS NULL"), 0)
        self.assertEqual(one("SELECT MAX(wakes) FROM deliveries"), 1)
        self.assertLessEqual(one("SELECT COUNT(DISTINCT at) FROM wakes"), store.HOURLY_WAKES)


if __name__ == "__main__":
    unittest.main()
