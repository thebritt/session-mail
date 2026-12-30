"""Resource lock (TTL lease) tests."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from session_mail import server, store

A, B, G = "claude:aaa", "claude:bbb", "generic:ggg"


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = store.DB
        store.DB = os.path.join(self.tmp.name, "mail.db")
        self.con = store.connect()
        for s, n in ((A, "jessie"), (B, "paul"), (G, "cursor-dev")):
            store.register(self.con, s, n)

    def tearDown(self):
        self.con.close()
        store.DB = self.prev_db
        self.tmp.cleanup()

    def test_normalization_and_validation(self):
        self.assertEqual(store.normalize_resource("file:./src\\auth//login.py/"), "file:src/auth/login.py")
        self.assertEqual(store.normalize_resource("BRANCH:feat/oauth/"), "branch:feat/oauth")
        self.assertEqual(store.normalize_resource("./src/app.py"), "src/app.py")
        for bad in ("", "   ", "file:../etc/passwd", "a/../../b", "bad\nname", "x" * 241):
            with self.assertRaises(store.MailError):
                store.normalize_resource(bad)

    def test_prefix_overlap_conflicts(self):
        res = store.acquire_lock(self.con, A, "file:src/auth", "refactoring auth", ttl=300)
        self.assertEqual(res["action"], "acquired")

        # Same owner can renew or lock child
        renew = store.acquire_lock(self.con, A, "file:src/auth", "still working", ttl=600)
        self.assertEqual(renew["action"], "renewed")

        # Different owner blocked on exact match, child path, and parent dir
        for conflicting in ("file:src/auth", "file:src/auth/login.py", "file:src"):
            with self.assertRaisesRegex(store.MailError, "Lock conflict.*jessie"):
                store.acquire_lock(self.con, B, conflicting, "edit")

        # Sibling with shared string prefix (NOT path ancestor) succeeds!
        ok = store.acquire_lock(self.con, B, "file:src/authorize.py", "different file")
        self.assertEqual(ok["owner"], "paul")

    def test_ttl_expiry_and_dead_session_auto_release(self):
        store.acquire_lock(self.con, A, "port:3000", "dev server", ttl=60)
        # Simulate expiry
        self.con.execute("UPDATE locks SET expires_at=? WHERE resource='port:3000'", (time.time() - 5,))
        self.assertEqual(store.list_locks(self.con), [])
        # Another session can now acquire it
        got = store.acquire_lock(self.con, B, "port:3000", "my server")
        self.assertEqual(got["owner"], "paul")

        # Tracked session goes ended -> lock auto-releases
        store.set_state(self.con, "paul", "ended")
        self.assertEqual(store.list_locks(self.con), [])
        got2 = store.acquire_lock(self.con, G, "port:3000", "generic client")
        self.assertEqual(got2["owner"], "cursor-dev")

        # Generic session with no status reported keeps lock until TTL
        self.assertEqual(len(store.list_locks(self.con)), 1)

        # Removing session cascades lock deletion
        store.remove(self.con, "cursor-dev")
        self.assertEqual(store.list_locks(self.con), [])

    def test_renew_release_and_force_unlock(self):
        store.acquire_lock(self.con, A, "file:a.py", ttl=60)
        store.acquire_lock(self.con, A, "file:b.py", ttl=60)
        renewed = store.renew_lock(self.con, A, "", ttl=1200)
        self.assertEqual(len(renewed), 2)

        with self.assertRaisesRegex(store.MailError, "not you"):
            store.release_lock(self.con, B, "file:a.py")

        self.assertEqual(store.release_lock(self.con, A, "file:a.py"), ["file:a.py"])
        self.assertEqual(store.force_unlock(self.con, resource="file:b.py"), 1)
        self.assertEqual(store.list_locks(self.con), [])

    def test_mcp_lock_tool_and_panel_visibility(self):
        out = server.call(
            self.con,
            "lock",
            {"session": A, "action": "acquire", "resource": "file:api/routes.py", "reason": "adding v2"},
        )
        self.assertIn("Lock acquired: file:api/routes.py", out)
        listed = server.call(self.con, "lock", {"session": B, "action": "list"})
        self.assertIn("file:api/routes.py", listed)
        self.assertIn("jessie", listed)

        panel_entry = next(p for p in store.panel(self.con) if p["name"] == "jessie")
        self.assertEqual(panel_entry["locks"], ["file:api/routes.py"])

        # Leaving releases locks automatically
        left = server.call(self.con, "leave", {"session": A})
        self.assertIn("Released 1 lock(s)", left)
        self.assertEqual(store.list_locks(self.con), [])


if __name__ == "__main__":
    unittest.main()
