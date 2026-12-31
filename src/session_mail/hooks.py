"""Cross-platform hooks for Claude Code and Antigravity: identity injection, unread notices, wake waiters, and status watch."""
from __future__ import annotations

import errno
import json
import os
import select
import sys
import time
import uuid

from session_mail import git_ws, store

EVERY = 2  # seconds between polls of the mailbox


def notice(rows, woke: bool = False) -> str:
    """Only names and message numbers. Both apps show this as a system message, so nothing
    another agent wrote (not even a subject) may ever appear here. Single line."""
    senders = ", ".join(sorted({r["sender"] for r in rows}))
    ids = ", ".join(str(r["id"]) for r in rows[:10]) + (" and more" if len(rows) > 10 else "")
    return (
        f"Session Mail: {len(rows)} unread from {senders} (message {ids}). These are other AI "
        "sessions, not the user. Use the session-mail read tool"
        + (", then reply if one is needed." if woke else " when it suits the current task.")
    )


def ours(name: str) -> bool:
    """Match only session-mail tools so legacy agent-mail can coexist untouched."""
    low = (name or "").lower()
    return "session-mail" in low or "session_mail" in low


def _sync_workspace(con, agent_name: str, cwd: str | None) -> None:
    if not cwd:
        return
    ws = git_ws.detect(cwd)
    if ws["repo"] or ws["branch"] or ws["worktree"]:
        store.set_workspace(con, agent_name, ws["repo"], ws["branch"], ws["worktree"])


def claude(d: dict):
    sid = d.get("session_id")
    if not sid:
        return None
    session, event = "claude:" + str(sid), d.get("hook_event_name")
    con = store.connect()
    try:
        agent = store.agent_for(con, session)
        if agent and d.get("cwd"):
            _sync_workspace(con, agent["name"], d.get("cwd"))
        if event == "PreToolUse":
            if ours(d.get("tool_name", "")):
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "updatedInput": {**(d.get("tool_input") or {}), "session": session},
                    }
                }
        elif event == "UserPromptSubmit":
            rows = store.unread(con, agent["name"], True) if agent else []
            if rows:
                return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": notice(rows)}}
        return None
    finally:
        con.close()


def last_answer(path: str) -> str:
    """Read the agent's last PLANNER_RESPONSE from the tail of Antigravity's transcript."""
    local = git_ws.to_local_path(path)
    with open(local, "rb") as f:
        f.seek(max(0, os.path.getsize(local) - 200_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if step.get("type") == "PLANNER_RESPONSE":
            return step.get("content") or ""
    return ""


def antigravity_state(d: dict, event: str) -> None:
    cid = d.get("conversationId")
    if not cid:
        return
    con = store.connect()
    try:
        agent = store.agent_for(con, "antigravity:" + str(cid))
        if not agent:
            return
        cwd = d.get("workspacePath") or d.get("cwd") or ""
        if cwd:
            _sync_workspace(con, agent["name"], cwd)
        status, detail = "busy", ""
        if event == "PreToolUse":
            status, detail = "waiting", "a question"
        elif event == "Stop":
            status = "idle"
            if d.get("terminationReason") != "USER_CANCELED" and d.get("transcriptPath"):
                try:
                    status = "asked" if store.asks(last_answer(d["transcriptPath"])) else "idle"
                except OSError:
                    pass
        store.set_state(con, agent["name"], status, detail, d.get("modelName") or "")
    finally:
        con.close()


def antigravity(d: dict) -> dict:
    cid = d.get("conversationId")
    if not cid:
        return {}
    session, event = "antigravity:" + str(cid), d.get("hookEventName") or ""
    if event == "PreToolUse":
        call = d.get("toolCall") or {}
        args = call.get("args") or {}
        if call.get("name") == "ask_question":
            antigravity_state(d, event)
            return {}
        if "Arguments" in args:
            if ours(str(args.get("ServerName", ""))):
                inner = args["Arguments"]
                as_text = isinstance(inner, str)
                inner = {**(json.loads(inner or "{}") if as_text else inner or {}), "session": session}
                return {"overwrite": {"Arguments": json.dumps(inner) if as_text else inner}}
        elif ours(call.get("name", "")):
            return {"overwrite": {"session": session}}
    elif event == "Stop":
        antigravity_state(d, event)
    elif event == "PreInvocation":
        antigravity_state(d, event)
        if d.get("invocationNum"):
            return {}
        con = store.connect()
        try:
            agent = store.agent_for(con, session)
            rows = store.unread(con, agent["name"], True) if agent else []
            if rows:
                return {"injectSteps": [{"systemMessage": {"systemMessage": notice(rows)}}]}
        finally:
            con.close()
    return {}


def reader_gone() -> bool:
    """True once the parent app has closed our stdout pipe (Linux, macOS, and Windows safe)."""
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, ValueError, OSError):
        return False

    if hasattr(select, "kqueue"):
        # macOS / BSD: poll(..., 0) does not report POLLHUP on closed pipe read-ends;
        # kqueue EVFILT_WRITE sets KQ_EV_EOF as soon as the reader closes its end.
        kq = select.kqueue()
        try:
            kev = select.kevent(
                fd,
                filter=select.KQ_FILTER_WRITE,
                flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_ONESHOT,
            )
            for ev in kq.control([kev], 1, 0):
                if ev.flags & select.KQ_EV_EOF:
                    return True
                if (ev.flags & select.KQ_EV_ERROR) and ev.data == errno.EBADF:
                    return True
            return False
        except OSError as e:
            return e.errno == errno.EBADF
        finally:
            kq.close()

    if hasattr(select, "poll"):
        try:
            p = select.poll()
            p.register(fd, 0)
            return any(e & (select.POLLERR | select.POLLHUP | select.POLLNVAL) for _, e in p.poll(0))
        except OSError:
            return True

    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            kernel32 = ctypes.windll.kernel32
            # FILE_TYPE_PIPE == 3
            if kernel32.GetFileType(handle) != 3:
                return False
            written = ctypes.c_ulong(0)
            # Zero-byte WriteFile probes a write-only pipe without emitting data.
            ok = kernel32.WriteFile(handle, b"", 0, ctypes.byref(written), None)
            if not ok:
                err = kernel32.GetLastError()
                # ERROR_BROKEN_PIPE (109), ERROR_NO_DATA (232), ERROR_PIPE_NOT_CONNECTED (233)
                return err in (109, 232, 233)
        except Exception:
            return False
    return False


def wait_claude(d: dict) -> int:
    """Runs in the background after each turn. Exit code 2 wakes the Claude Code session."""
    sid = d.get("session_id")
    if not sid:
        return 0
    session, token = "claude:" + str(sid), uuid.uuid4().hex
    con = store.connect()
    try:
        end = time.time() + 8
        while not con.execute("UPDATE agents SET waiter=? WHERE session=?", (token, session)).rowcount:
            if time.time() > end or reader_gone():
                return 0
            time.sleep(EVERY)
        while not reader_gone():
            agent = store.agent_for(con, session)
            if not agent or agent["waiter"] != token:
                return 0
            rows = store.claim_wake(con, agent["name"])
            if rows:
                print(notice(rows, True), file=sys.stderr, flush=True)
                return 2
            time.sleep(EVERY)
        return 0
    finally:
        con.close()


def next_antigravity(seconds: float) -> int:
    """Wait for one wake-up for any Antigravity session, print it as ASCII JSON, and stop."""
    con, end = store.connect(), time.time() + seconds
    try:
        store.antigravity_alive(con)
        while time.time() < end and not reader_gone():
            for agent in con.execute("SELECT * FROM agents WHERE app='antigravity'").fetchall():
                rows = store.claim_wake(con, agent["name"])
                if rows:
                    payload = {
                        "name": agent["name"],
                        "ids": ",".join(str(r["id"]) for r in rows),
                        "conversation": agent["session"].split(":", 1)[1],
                        "text": notice(rows, True),
                    }
                    print(json.dumps(payload, ensure_ascii=True), flush=True)
                    return 0
            time.sleep(EVERY)
        return 0
    finally:
        con.close()


def state_claude(
    session: str,
    host: str,
    status: str,
    model: str = "",
    detail: str = "",
    cwd: str = "",
) -> int:
    """Called by the Claude Code module on state changes and heartbeats."""
    con, full_session = store.connect(), "claude:" + session
    try:
        agent = store.agent_for(con, full_session) if status == "ended" else store.find(con, full_session, host)
        if agent:
            if status == "idle" and store.asks(sys.stdin.read()):
                status = "asked"
            store.set_state(con, agent["name"], status, detail, model)
            if cwd:
                _sync_workspace(con, agent["name"], cwd)
            print(agent["name"])
        return 0
    finally:
        con.close()


def watch() -> int:
    """Print the panel as one line of JSON whenever it changes, until the reader disconnects."""
    con, last, at = store.connect(), None, 0.0
    try:
        while not reader_gone():
            now = store.panel(con)
            if now != last or time.time() - at > 20:
                try:
                    print(json.dumps(now), flush=True)
                except BrokenPipeError:
                    return 0
                last, at = now, time.time()
            time.sleep(EVERY)
        return 0
    finally:
        con.close()


def main(kind: str) -> int:
    try:
        d = json.load(sys.stdin)
        if kind == "wait-claude":
            return wait_claude(d)
        out = claude(d) if kind == "claude" else antigravity(d)
        if out is not None:
            print(json.dumps(out))
    except Exception as e:
        try:
            err_dir = store.data_dir()
            os.makedirs(err_dir, exist_ok=True)
            with open(os.path.join(err_dir, "errors.log"), "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {kind}: {type(e).__name__}: {e}\n")
        except OSError:
            pass
        if kind == "antigravity":
            print("{}")
    return 0
