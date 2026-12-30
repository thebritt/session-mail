"""Command-line interface for session-mail."""
from __future__ import annotations

import argparse
import sys

from session_mail import __version__, git_ws, installer, store
from session_mail.server import show

HELP = """session-mail                              who is registered, workspace/branch, locks, unread/held
session-mail log [N]                      the last N messages (default 20)
session-mail thread ID                    one whole exchange
session-mail search WORDS...              find messages (subject, body, or ref)
session-mail locks [--owner NAME]         show active TTL resource locks
session-mail unlock RESOURCE|--owner N|--all
                                          force-release lock(s)
session-mail worktree list [PATH]         list git worktrees with session & lock owners
session-mail worktree add BRANCH [--base REF] [--path DIR] [--repo PATH] [--agent NAME]
session-mail worktree remove TARGET [--repo PATH] [--force]
session-mail pause | resume               pause or resume wake-ups globally
session-mail allow THREAD                 grant a thread 6 more wake-ups
session-mail key NAME                     show the reclaim key for a session
session-mail remove NAME                  unregister a session and release its locks
session-mail install [--claude] [--antigravity] [--generic] [--app NAME] [--wsl DISTRO] [--windows-home DIR] [--dry-run]
session-mail doctor                       check environment, DB health, and installed plugins"""


def _cmd_status(con) -> int:
    print("Wake-ups are " + ("PAUSED" if store.paused(con) else "on"))
    doing = {p["name"]: p for p in store.panel(con)}
    rows = con.execute("SELECT * FROM agents ORDER BY name").fetchall()
    if not rows:
        print("Nobody is registered.")
    # Build every row first, then size each column to its widest cell, so a long name, role,
    # model or branch can never run into the next column.
    table = []
    for r in rows:
        p = doing[r["name"]]
        label = f"{r['name']} ({r['role']})" if r["role"] else r["name"]
        ws = f"[{r['repo'] or '?'}@{r['branch']}]" if r["branch"] else (f"[{r['repo']}]" if r["repo"] else "")
        mail = f"{len(store.unread(con, r['name']))} unread"
        if p["locks"]:
            mail += f", {len(p['locks'])} lock(s)"
        table.append((r, p, [label, p["model"], p["text"], ws, mail, r["about"]]))
    widths = [max((len(cells[i]) for _, _, cells in table), default=0) for i in range(5)]
    for r, p, cells in table:
        print("  ".join(c.ljust(w) for c, w in zip(cells, widths + [0])).rstrip())
        for w in p["warnings"]:
            print(f"    WARNING: {w}")
        for t in con.execute(
            "SELECT DISTINCT m.thread FROM deliveries d JOIN messages m ON "
            "m.id=d.message WHERE d.recipient=? AND d.read_at IS NULL AND m.needs_reply=1",
            (r["name"],),
        ).fetchall():
            why = store.blocked(con, r["name"], t["thread"])
            if why:
                print(f"    thread {t['thread']} {why}")
    locks = store.list_locks(con)
    if locks:
        print("\nActive locks:")
        for lk in locks:
            why = f"  ({lk['reason']})" if lk["reason"] else ""
            print(f"  {lk['resource']:<32}  {lk['owner']:<14}  {lk['remaining']:<8}{why}")
    return 0


def _cmd_locks(con, args: list[str]) -> int:
    p = argparse.ArgumentParser(prog="session-mail locks")
    p.add_argument("--owner", default="")
    p.add_argument("--prefix", default="")
    ns = p.parse_args(args)
    locks = store.list_locks(con, owner=ns.owner, prefix=ns.prefix)
    if not locks:
        print("No active locks.")
        return 0
    for lk in locks:
        why = f"  ({lk['reason']})" if lk["reason"] else ""
        print(f"{lk['resource']:<32}  {lk['owner']:<14}  expires in {lk['remaining']:<8}{why}")
    return 0


def _cmd_unlock(con, args: list[str]) -> int:
    p = argparse.ArgumentParser(prog="session-mail unlock")
    p.add_argument("resource", nargs="?", default="")
    p.add_argument("--owner", default="")
    p.add_argument("--all", dest="all_locks", action="store_true")
    ns = p.parse_args(args)
    if not (ns.resource or ns.owner or ns.all_locks):
        p.error("Specify a resource, --owner NAME, or --all.")
    n = store.force_unlock(con, resource=ns.resource, owner=ns.owner, all_locks=ns.all_locks)
    print(f"Released {n} lock(s)." if n else "No matching locks.")
    return 0


def _cmd_worktree(con, args: list[str]) -> int:
    sub = args[0] if args else "list"
    rest = args[1:] if args else []

    if sub == "list":
        repo_path = rest[0] if rest else None
        wts = git_ws.list_worktrees(repo_path)
        agents = con.execute("SELECT name, worktree FROM agents ORDER BY name").fetchall()
        locks = {lk["resource"]: lk["owner"] for lk in store.list_locks(con, prefix="branch:")}
        for wt in wts:
            wt_key = store._path_key(str(wt["worktree"]))
            owners = [r["name"] for r in agents if r["worktree"] and store._path_key(r["worktree"]) == wt_key]
            b = str(wt.get("branch") or "(detached)")
            lk_owner = locks.get(f"branch:{wt['repo']}/{b}") or locks.get(f"branch:{b}")
            tags = []
            if wt.get("primary"):
                tags.append("primary")
            if owners:
                tags.append("sessions=" + ",".join(owners))
            if lk_owner:
                tags.append("lock=" + lk_owner)
            print(f"{wt['worktree']}  [{b}]" + (f"  ({'; '.join(tags)})" if tags else ""))
        return 0

    if sub == "add":
        p = argparse.ArgumentParser(prog="session-mail worktree add")
        p.add_argument("branch")
        p.add_argument("--base", default=None)
        p.add_argument("--path", default=None)
        p.add_argument("--repo", default=None)
        p.add_argument("--agent", default=None)
        ns = p.parse_args(rest)
        created = git_ws.add_worktree(ns.branch, repo_path=ns.repo, base=ns.base, target_path=ns.path)
        if ns.agent:
            row = con.execute("SELECT session FROM agents WHERE name=?", (ns.agent.lower(),)).fetchone()
            if row:
                store.set_workspace(con, ns.agent.lower(), str(created["repo"]), str(created["branch"]), str(created["worktree"]))
                store.acquire_lock(con, row["session"], f"branch:{created['repo']}/{created['branch']}", reason=f"worktree for {created['branch']}")
        print(f"Created worktree: {created['worktree']} [{created['branch']}]")
        return 0

    if sub == "remove":
        p = argparse.ArgumentParser(prog="session-mail worktree remove")
        p.add_argument("target")
        p.add_argument("--repo", default=None)
        p.add_argument("--force", action="store_true")
        ns = p.parse_args(rest)
        removed = git_ws.remove_worktree(ns.target, repo_path=ns.repo, force=ns.force)
        if removed["branch"]:
            store.force_unlock(con, resource=f"branch:{removed['repo']}/{removed['branch']}")
        print(f"Removed worktree: {removed['worktree']} [{removed['branch']}]")
        return 0

    print("Usage: session-mail worktree [list|add|remove] ...", file=sys.stderr)
    return 2


def _cmd_install(args: list[str]) -> int:
    p = argparse.ArgumentParser(prog="session-mail install")
    p.add_argument("--claude", action="store_true")
    p.add_argument("--antigravity", action="store_true")
    p.add_argument("--generic", action="store_true")
    p.add_argument("--app", default="generic")
    p.add_argument("--wsl", dest="wsl_distro", default=None)
    p.add_argument("--windows-home", default=None)
    p.add_argument("--claude-dir", default=None)
    p.add_argument("--antigravity-dir", default=None)
    p.add_argument("--dry-run", action="store_true")
    ns = p.parse_args(args)
    for line in installer.install(
        claude=ns.claude,
        antigravity=ns.antigravity,
        generic=ns.generic,
        app=ns.app,
        wsl_distro=ns.wsl_distro,
        windows_home=ns.windows_home,
        claude_dir=ns.claude_dir,
        antigravity_dir=ns.antigravity_dir,
        dry_run=ns.dry_run,
    ):
        print(line)
    return 0


def main(argv: list[str] | None = None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    cmd = a[0] if a else "status"

    if cmd in ("-V", "--version", "version"):
        print(f"session-mail {__version__}")
        return 0
    if cmd in ("-h", "--help", "help"):
        print(HELP)
        return 0
    if cmd == "serve":
        p = argparse.ArgumentParser(prog="session-mail serve")
        p.add_argument("--app", default=None, help="Adapter mode: claude, antigravity, or generic/custom client name")
        ns = p.parse_args(a[1:])
        from session_mail import server
        return server.main(app_mode=ns.app)
    if cmd == "hook":
        from session_mail import hooks
        return hooks.main(*a[1:])
    if cmd == "state":
        from session_mail import hooks
        return hooks.state_claude(*a[1:])
    if cmd == "watch":
        from session_mail import hooks
        return hooks.watch()
    if cmd == "next-antigravity":
        from session_mail import hooks
        return hooks.next_antigravity(float(a[1]))
    if cmd == "install":
        return _cmd_install(a[1:])
    if cmd == "doctor":
        for line in installer.doctor():
            print(line)
        return 0

    con = store.connect()
    try:
        if cmd == "unclaim":
            store.unclaim(con, a[1], [int(i) for i in a[2].split(",") if i])
            return 0
        if cmd == "status":
            return _cmd_status(con)
        if cmd == "log":
            n = int(a[1]) if len(a) > 1 else 20
            for m in store.search(con, limit=n)[::-1]:
                print(show(m, False) + "\n")
            return 0
        if cmd == "thread":
            for m in con.execute("SELECT * FROM messages WHERE thread=? ORDER BY id", (int(a[1]),)):
                print(show(m) + "\n")
            return 0
        if cmd == "search":
            for m in store.search(con, " ".join(a[1:])):
                print(show(m, False) + "\n")
            return 0
        if cmd == "locks":
            return _cmd_locks(con, a[1:])
        if cmd == "unlock":
            return _cmd_unlock(con, a[1:])
        if cmd == "worktree":
            return _cmd_worktree(con, a[1:])
        if cmd in ("pause", "resume"):
            store.set_paused(con, cmd == "pause")
            print("Wake-ups are " + ("paused." if cmd == "pause" else "on."))
            return 0
        if cmd == "allow":
            store.allow(con, int(a[1]))
            print(f"Thread {a[1]} may cause {store.THREAD_WAKES} more wake-ups.")
            return 0
        if cmd == "key":
            print(store.key_for(con, a[1]) or "Nobody has that name.")
            return 0
        if cmd == "remove":
            print("Removed." if store.remove(con, a[1]) else "Nobody has that name.")
            return 0
        print(HELP)
        return 0
    except store.MailError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
