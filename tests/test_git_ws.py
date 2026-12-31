"""Git repo/branch/worktree detection, collision alerts, and thin worktree helper tests."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from session_mail import git_ws, server, store

A, B = "claude:aaa", "antigravity:bbb"


def _git(cwd: str, *args: str) -> None:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {args} failed: {r.stderr}")


class GitWorktreeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = store.DB
        store.DB = os.path.join(self.tmp.name, "mail.db")
        self.con = store.connect()
        store.register(self.con, A, "jessie")
        store.register(self.con, B, "gemini")

        self.repo = os.path.join(self.tmp.name, "demo-repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Tester")
        with open(os.path.join(self.repo, "README.md"), "w", encoding="utf-8") as f:
            f.write("hello\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self):
        self.con.close()
        store.DB = self.prev_db
        self.tmp.cleanup()

    def test_pure_python_git_detection_main_subdir_and_worktree(self):
        sub = os.path.join(self.repo, "src", "nested")
        os.makedirs(sub)
        info = git_ws.detect(sub)
        self.assertEqual(info["repo"], "demo-repo")
        self.assertEqual(info["branch"], "main")
        self.assertEqual(info["worktree"].lower(), os.path.realpath(self.repo).replace("\\", "/").lower())

        # Create a worktree and verify pure-Python detection resolves canonical repo name & branch
        created = git_ws.add_worktree("feat/auth", repo_path=self.repo)
        self.assertTrue(created["created_branch"])
        wt_info = git_ws.detect(str(created["worktree"]))
        self.assertEqual(wt_info["repo"], "demo-repo")
        self.assertEqual(wt_info["branch"], "feat/auth")
        self.assertEqual(wt_info["worktree"].lower(), str(created["worktree"]).lower())

        # Non-git directory returns empty strings
        nongit = os.path.join(self.tmp.name, "plain-dir")
        os.makedirs(nongit)
        self.assertEqual(git_ws.detect(nongit), {"repo": "", "branch": "", "worktree": ""})

    def test_collision_detection(self):
        wt_norm = os.path.realpath(self.repo).replace("\\", "/")
        store.set_workspace(self.con, "jessie", "demo-repo", "main", wt_norm)
        store.set_workspace(self.con, "gemini", "demo-repo", "main", wt_norm)
        warns = store.collisions(self.con)
        self.assertIn("jessie", warns)
        self.assertIn("gemini", warns)
        self.assertTrue(any("shared worktree" in w for w in warns["jessie"]))
        self.assertTrue(any("shared branch" in w for w in warns["jessie"]))

        # Move gemini to a separate branch & worktree -> collision clears
        store.set_workspace(self.con, "gemini", "demo-repo", "feat/ui", wt_norm + "-ui")
        self.assertEqual(store.collisions(self.con), {})

    def test_worktree_mcp_lifecycle_and_safety(self):
        # Add worktree via MCP -> creates worktree, updates session workspace, acquires branch lock
        out = server.call(
            self.con,
            "worktree",
            {"session": A, "action": "add", "branch": "feat/locks", "repo_path": self.repo},
        )
        self.assertIn("Worktree ready", out)
        self.assertIn("locked branch:demo-repo/feat/locks", out)

        # Second agent cannot add the same branch (blocked by lock)
        with self.assertRaisesRegex(store.MailError, "Lock conflict.*jessie"):
            server.call(
                self.con,
                "worktree",
                {"session": B, "action": "add", "branch": "feat/locks", "repo_path": self.repo},
            )

        # List shows owner & lock
        listed = server.call(self.con, "worktree", {"session": B, "action": "list", "repo_path": self.repo})
        self.assertIn("feat/locks", listed)
        self.assertIn("sessions: jessie", listed)
        self.assertIn("locked by jessie", listed)

        # Dirty worktree cannot be removed via MCP
        wt_path = store.agent_for(self.con, A)["worktree"]
        dirty = os.path.join(wt_path, "untracked.txt")
        with open(dirty, "w", encoding="utf-8") as f:
            f.write("wip\n")
        with self.assertRaisesRegex(store.MailError, "uncommitted changes"):
            server.call(
                self.con,
                "worktree",
                {"session": A, "action": "remove", "branch": "feat/locks", "repo_path": self.repo},
            )
        os.remove(dirty)

        # Primary worktree cannot be removed
        with self.assertRaisesRegex(store.MailError, "primary"):
            server.call(
                self.con,
                "worktree",
                {"session": A, "action": "remove", "branch": "main", "repo_path": self.repo},
            )

        # Another session can't remove a worktree whose branch jessie has locked
        with self.assertRaisesRegex(store.MailError, "locked by jessie"):
            server.call(
                self.con,
                "worktree",
                {"session": B, "action": "remove", "branch": "feat/locks", "repo_path": self.repo},
            )
        self.assertTrue(os.path.isdir(wt_path))

        # Clean worktree removes cleanly, frees branch lock, and clears caller's stale workspace
        removed = server.call(
            self.con,
            "worktree",
            {"session": A, "action": "remove", "branch": "feat/locks", "repo_path": self.repo},
        )
        self.assertIn("Removed worktree", removed)
        self.assertEqual(store.list_locks(self.con), [])
        after = store.agent_for(self.con, A)
        self.assertEqual((after["branch"], after["worktree"]), ("", ""))

    def test_worktree_remove_refuses_another_live_sessions_workspace(self):
        # Worktree made outside the MCP tool (no branch lock), but jessie works in it.
        created = git_ws.add_worktree("feat/cli", repo_path=self.repo)
        store.set_workspace(self.con, "jessie", "demo-repo", "feat/cli", str(created["worktree"]))
        args = {"session": B, "action": "remove", "branch": "feat/cli", "repo_path": self.repo}
        with self.assertRaisesRegex(store.MailError, "jessie is working in"):
            server.call(self.con, "worktree", args)
        self.assertTrue(os.path.isdir(str(created["worktree"])))

        # Once jessie's session has ended, the worktree is fair game.
        store.set_state(self.con, "jessie", "ended")
        self.assertIn("Removed worktree", server.call(self.con, "worktree", args))

    @unittest.skipUnless(os.name == "posix", "symlink canonicalization check")
    def test_symlinked_worktree_matches_canonical_path(self):
        link = os.path.join(self.tmp.name, "repo-link")
        os.symlink(self.repo, link)
        self.assertEqual(git_ws.detect(link)["worktree"], git_ws.detect(self.repo)["worktree"])
        self.assertEqual(store._path_key(link), store._path_key(self.repo))

    def test_invalid_branch_name_rejected(self):
        with self.assertRaises(store.MailError):
            git_ws.add_worktree("--evil", repo_path=self.repo)
        with self.assertRaises(store.MailError):
            git_ws.add_worktree("bad..branch", repo_path=self.repo)


if __name__ == "__main__":
    unittest.main()
