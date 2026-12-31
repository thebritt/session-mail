"""The mailbox store: one SQLite WAL file, wake-up budgets, TTL locks, and workspace tracking."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import time

SCHEMA_VERSION = 3
THREAD_WAKES = 6       # wake-ups one thread may cause before the user has to allow more
HOURLY_WAKES = 12      # wake-ups one agent may get in an hour
RETRY_AFTER = 120      # seconds before an unread wake-up is tried once more
MAX_BODY = 20000
MAX_REF = 240
MAX_ROLE = 40
MAX_RESOURCE = 240
DEFAULT_LOCK_TTL = 900  # 15 minutes
MIN_LOCK_TTL = 30
MAX_LOCK_TTL = 7200     # 2 hours
STALE = 150             # seconds without a heartbeat before a tracked session counts as not running
RESERVED = {"all", "user", "system"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  name TEXT PRIMARY KEY,
  app TEXT NOT NULL,
  session TEXT NOT NULL UNIQUE,
  about TEXT NOT NULL DEFAULT '',
  registered_at REAL NOT NULL,
  last_seen REAL NOT NULL,
  waiter TEXT,
  host TEXT NOT NULL DEFAULT '',
  key TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  state_at REAL NOT NULL DEFAULT 0,
  repo TEXT NOT NULL DEFAULT '',
  branch TEXT NOT NULL DEFAULT '',
  worktree TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY,
  thread INTEGER,
  reply_to INTEGER,
  sender TEXT NOT NULL,
  sender_app TEXT NOT NULL,
  sender_session TEXT NOT NULL,
  sent_to TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  needs_reply INTEGER NOT NULL,
  sent_at REAL NOT NULL,
  ref TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS deliveries(
  message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  recipient TEXT NOT NULL,
  woken_at REAL,
  wakes INTEGER NOT NULL DEFAULT 0,
  read_at REAL,
  PRIMARY KEY(message, recipient)
);
CREATE INDEX IF NOT EXISTS unread ON deliveries(recipient, read_at);
CREATE TABLE IF NOT EXISTS wakes(
  agent TEXT NOT NULL,
  thread INTEGER NOT NULL,
  at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS wakes_at ON wakes(at);
CREATE TABLE IF NOT EXISTS allowed(
  thread INTEGER PRIMARY KEY,
  at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locks(
  resource TEXT PRIMARY KEY,
  owner TEXT NOT NULL REFERENCES agents(name) ON DELETE CASCADE,
  reason TEXT NOT NULL DEFAULT '',
  acquired_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS locks_owner ON locks(owner);
CREATE INDEX IF NOT EXISTS locks_expires ON locks(expires_at);
"""

# Columns added after v1.0/v1.1 so older agent-mail or session-mail DBs upgrade cleanly.
AGENT_MIGRATIONS = {
    "host": "TEXT NOT NULL DEFAULT ''",
    "key": "TEXT NOT NULL DEFAULT ''",
    "model": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT ''",
    "detail": "TEXT NOT NULL DEFAULT ''",
    "state_at": "REAL NOT NULL DEFAULT 0",
    "repo": "TEXT NOT NULL DEFAULT ''",
    "branch": "TEXT NOT NULL DEFAULT ''",
    "worktree": "TEXT NOT NULL DEFAULT ''",
    "role": "TEXT NOT NULL DEFAULT ''",
}
MESSAGE_MIGRATIONS = {
    "ref": "TEXT NOT NULL DEFAULT ''",
}

# Optional module-level override for tests.
DB: str | None = None


def db_path() -> str:
    """Resolve the SQLite database path (isolated from legacy agent-mail by default)."""
    if DB:
        return DB
    env = os.environ.get("SESSION_MAIL_DB")
    if env:
        return os.path.expanduser(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "session-mail", "mail.db")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(xdg, "session-mail", "mail.db")


def data_dir() -> str:
    return os.path.dirname(os.path.abspath(db_path()))


class MailError(Exception):
    """An actionable error message the calling agent or user can read and fix."""


class write:
    """One write transaction. Takes the SQLite write lock up front to prevent read-then-write races."""
    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def __enter__(self):
        self.con.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, kind, *_):
        self.con.execute("ROLLBACK" if kind else "COMMIT")


def _chmod_private(path: str, mode: int) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _add_missing_columns(con: sqlite3.Connection, table: str, cols: dict[str, str]) -> None:
    have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    for col, ddl in cols.items():
        if col not in have:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:
                if "duplicate" not in str(e).lower():
                    raise


def connect(path: str | None = None) -> sqlite3.Connection:
    target = os.path.abspath(path or db_path())
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    _chmod_private(parent, 0o700)

    con = sqlite3.connect(target, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA foreign_keys=ON")

    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver < SCHEMA_VERSION:
        with write(con):
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            if ver < SCHEMA_VERSION:
                for stmt in SCHEMA.split(";"):
                    stmt = stmt.strip()
                    if stmt:
                        con.execute(stmt)
                _add_missing_columns(con, "agents", AGENT_MIGRATIONS)
                _add_missing_columns(con, "messages", MESSAGE_MIGRATIONS)
                con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    _chmod_private(target, 0o600)
    return con


# ── Sessions & registration ───────────────────────────────────────────────────

def agent_for(con: sqlite3.Connection, session: str):
    return con.execute("SELECT * FROM agents WHERE session=?", (session,)).fetchone()


def find(con: sqlite3.Connection, session: str, host: str = ""):
    """Find this session's registration, migrating across rewinds/clears via `host`."""
    row = agent_for(con, session)
    if host and row is None:
        con.execute(
            "UPDATE agents SET session=?, waiter=NULL "
            "WHERE name=(SELECT name FROM agents WHERE host=? ORDER BY registered_at DESC LIMIT 1)",
            (session, host),
        )
    elif host and row is not None and row["host"] != host:
        con.execute("UPDATE agents SET host=? WHERE name=?", (host, row["name"]))
    else:
        return row
    return agent_for(con, session)


def key_for(con: sqlite3.Connection, name: str) -> str | None:
    """Return (or mint) the reclaim key for a registered agent."""
    con.execute(
        "UPDATE agents SET key=? WHERE name=? AND key=''",
        ("sm-" + secrets.token_hex(6), name),
    )
    row = con.execute("SELECT key FROM agents WHERE name=?", (name,)).fetchone()
    return row["key"] if row else None


def me(con: sqlite3.Connection, session: str):
    row = agent_for(con, session)
    if not row:
        raise MailError(
            "This session isn't registered. If it was, its id changed: call register "
            "with the same name and the key you were given. Otherwise ask the user."
        )
    con.execute("UPDATE agents SET last_seen=? WHERE name=?", (time.time(), row["name"]))
    return row


def register(
    con: sqlite3.Connection,
    session: str,
    name: str,
    about: str = "",
    key: str = "",
    repo: str = "",
    branch: str = "",
    worktree: str = "",
    role: str = "",
) -> str:
    name = (name or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,23}", name) or name in RESERVED:
        raise MailError(
            "Use 2 to 24 letters, digits or dashes, starting with a letter. "
            "'all', 'user' and 'system' are taken."
        )
    role = (role or "").strip()
    clear_role = role == "-"
    if clear_role:
        role = ""
    elif role and not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,39}", role):
        raise MailError(
            f"Role must start with a letter and use at most {MAX_ROLE} letters, digits, spaces, "
            "underscores, or dashes (e.g. 'Builder', 'Auditor'), or '-' to clear."
        )
    now = time.time()
    repo = (repo or "").strip()
    branch = (branch or "").strip()
    worktree = _norm_path(worktree) if worktree else ""
    with write(con):
        old = con.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
        if old and old["session"] != session:
            if not key:
                raise MailError(
                    f"'{name}' belongs to another session. If that was you before your id "
                    f"changed, call register again with your key. The user can show it "
                    f"with: session-mail key {name}. Otherwise pick another name."
                )
            if not old["key"] or not secrets.compare_digest(key.strip().encode(), old["key"].encode()):
                raise MailError(f"That isn't the key for '{name}'.")
            if running(con, old) and (old["app"] == "claude" or old["status"] in ("busy", "waiting")):
                raise MailError(
                    f"'{name}' is still running in another session. If you are a copy of it, "
                    f"pick another name. The user can free it with: session-mail remove {name}"
                )
        # If this session already had a different name, transfer or drop the old row.
        con.execute("DELETE FROM agents WHERE session=? AND name<>?", (session, name))
        app = session.split(":", 1)[0]
        if old:
            if old["session"] != session:
                con.execute(
                    "UPDATE agents SET host='', waiter=NULL, status='', detail='', state_at=0 "
                    "WHERE name=?",
                    (name,),
                )
            role_sql = "role=''" if clear_role else "role=COALESCE(NULLIF(?,''),role)"
            params = (
                (session, app, about, repo, branch, worktree, now, now, name)
                if clear_role
                else (session, app, about, role, repo, branch, worktree, now, now, name)
            )
            con.execute(
                f"UPDATE agents SET session=?, app=?, about=COALESCE(NULLIF(?,''),about), "
                f"{role_sql}, "
                f"repo=COALESCE(NULLIF(?,''),repo), branch=COALESCE(NULLIF(?,''),branch), "
                f"worktree=COALESCE(NULLIF(?,''),worktree), registered_at=?, last_seen=? WHERE name=?",
                params,
            )
        else:
            con.execute(
                "INSERT INTO agents(name,app,session,about,role,repo,branch,worktree,registered_at,last_seen) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (name, app, session, about, role, repo, branch, worktree, now, now),
            )
    return name


def remove(con: sqlite3.Connection, name: str) -> int:
    with write(con):
        # ON DELETE CASCADE releases locks automatically; explicit delete handles pre-FK connections too.
        con.execute("DELETE FROM locks WHERE owner=?", (name,))
        return con.execute("DELETE FROM agents WHERE name=?", (name,)).rowcount


# ── Messaging & wake-ups ──────────────────────────────────────────────────────

def send(
    con: sqlite3.Connection,
    session: str,
    to: str = "",
    subject: str = "",
    body: str = "",
    reply_to: int | None = None,
    needs_reply: bool = False,
    ref: str = "",
) -> dict:
    sender = me(con, session)
    body = (body or "").strip()
    ref = (ref or "").strip()
    if not body:
        raise MailError("The message is empty.")
    if len(body) > MAX_BODY:
        raise MailError(f"Over {MAX_BODY} characters. Put it in a file and send the path.")
    if len(ref) > MAX_REF:
        raise MailError(f"Reference is over {MAX_REF} characters.")
    with write(con):
        thread = None
        if reply_to:
            old = con.execute(
                "SELECT m.* FROM messages m LEFT JOIN deliveries d ON d.message=m.id AND d.recipient=? "
                "WHERE m.id=? AND (m.sender=? OR d.recipient IS NOT NULL)",
                (sender["name"], reply_to, sender["name"]),
            ).fetchone()
            if not old:
                raise MailError(f"Message {reply_to} isn't one you sent or received.")
            thread = old["thread"]
            to = to or (old["sent_to"] if old["sender"] == sender["name"] else old["sender"])
            subject = subject or old["subject"]
        to = (to or "").strip().lower()
        if not subject:
            raise MailError("Give the message a subject.")
        if to == "all":
            names = [
                r["name"]
                for r in con.execute(
                    "SELECT name FROM agents WHERE name<>? ORDER BY name", (sender["name"],)
                )
            ]
        else:
            names = sorted({n.strip() for n in to.split(",") if n.strip()})
            for n in names:
                if n == sender["name"]:
                    raise MailError("You can't send a message to yourself.")
                if not con.execute("SELECT 1 FROM agents WHERE name=?", (n,)).fetchone():
                    raise MailError(f"Nobody is registered as '{n}'. Call who to see the names.")
        if not names:
            raise MailError("There is nobody to send this to.")
        mid = con.execute(
            "INSERT INTO messages(thread,reply_to,sender,sender_app,sender_session,sent_to,subject,"
            "body,needs_reply,sent_at,ref) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                thread,
                reply_to,
                sender["name"],
                sender["app"],
                session,
                ",".join(names),
                subject,
                body,
                int(bool(needs_reply)),
                time.time(),
                ref,
            ),
        ).lastrowid
        if thread is None:
            con.execute("UPDATE messages SET thread=id WHERE id=?", (mid,))
            thread = mid
        con.executemany(
            "INSERT INTO deliveries(message,recipient) VALUES(?,?)",
            [(mid, n) for n in names],
        )
    return {
        "id": mid,
        "thread": thread,
        "to": {
            n: "arrives on their next turn (no reply needed)"
            if not needs_reply
            else blocked(con, n, thread) or "will wake them"
            for n in names
        },
    }


def paused(con: sqlite3.Connection) -> bool:
    return setting(con, "paused") == "1"


def set_paused(con: sqlite3.Connection, on: bool) -> None:
    con.execute("INSERT OR REPLACE INTO settings VALUES('paused',?)", ("1" if on else "0",))


def allow(con: sqlite3.Connection, thread: int) -> None:
    con.execute("INSERT OR REPLACE INTO allowed VALUES(?,?)", (thread, time.time()))


def blocked(con: sqlite3.Connection, name: str, thread: int) -> str | None:
    """Why this thread may not wake this agent now, or None if it may."""
    if paused(con):
        return "held: the user paused wake-ups; arrives on their next turn"
    since = con.execute("SELECT at FROM allowed WHERE thread=?", (thread,)).fetchone()
    used = con.execute(
        "SELECT COUNT(*) FROM wakes WHERE thread=? AND at>?",
        (thread, since["at"] if since else 0),
    ).fetchone()[0]
    if used >= THREAD_WAKES:
        return (
            f"held: this thread has used its {THREAD_WAKES} wake-ups; arrives on their next "
            f"turn. The user can allow more"
        )
    used = con.execute(
        "SELECT COUNT(*) FROM wakes WHERE agent=? AND at>?",
        (name, time.time() - 3600),
    ).fetchone()[0]
    if used >= HOURLY_WAKES:
        return f"held: {name} has had {HOURLY_WAKES} wake-ups this hour; arrives on their next turn"
    return None


def claim_wake(con: sqlite3.Connection, name: str):
    """Take the messages that should wake this agent now. Each is tried twice at most."""
    query = (
        "SELECT m.id, m.thread, m.sender, m.subject FROM deliveries d "
        "JOIN messages m ON m.id=d.message WHERE d.recipient=? AND d.read_at IS NULL "
        "AND m.needs_reply=1 AND (d.wakes=0 OR (d.wakes=1 AND d.woken_at<?)) ORDER BY m.id"
    )
    if not con.execute(query, (name, time.time() - RETRY_AFTER)).fetchone():
        return []
    with write(con):
        now, got, threads = time.time(), [], {}
        # Keep the wakes table compact by pruning entries older than 7 days
        # (well past both hourly and typical thread budgets; allowed timestamps remain intact).
        con.execute("DELETE FROM wakes WHERE at < ?", (now - 7 * 86400,))
        for m in con.execute(query, (name, now - RETRY_AFTER)).fetchall():
            t = m["thread"]
            if t not in threads:
                threads[t] = blocked(con, name, t) is None
                if threads[t]:
                    # Record the wake now, so the hourly budget check for the next thread
                    # in this same claim counts it (otherwise one claim can overshoot the cap).
                    con.execute("INSERT INTO wakes VALUES(?,?,?)", (name, t, now))
            if threads[t]:
                got.append(m)
        for m in got:
            con.execute(
                "UPDATE deliveries SET wakes=wakes+1, woken_at=? "
                "WHERE message=? AND recipient=?",
                (now, m["id"], name),
            )
    return got


def unclaim(con: sqlite3.Connection, name: str, ids: list[int]) -> None:
    """The wake-up didn't get through, so give the messages back."""
    with write(con):
        for i in ids:
            row = con.execute(
                "SELECT m.thread, d.woken_at FROM deliveries d JOIN messages m "
                "ON m.id=d.message WHERE m.id=? AND d.recipient=?",
                (i, name),
            ).fetchone()
            if row and row["woken_at"]:
                con.execute(
                    "DELETE FROM wakes WHERE agent=? AND thread=? AND at=?",
                    (name, row["thread"], row["woken_at"]),
                )
                con.execute(
                    "UPDATE deliveries SET wakes=MAX(wakes-1,0), woken_at=NULL "
                    "WHERE message=? AND recipient=?",
                    (i, name),
                )


def unread(con: sqlite3.Connection, name: str, skip_recent: bool = False):
    return con.execute(
        "SELECT m.id, m.sender, m.subject FROM deliveries d JOIN messages m ON m.id=d.message "
        "WHERE d.recipient=? AND d.read_at IS NULL AND (?=0 OR d.woken_at IS NULL OR d.woken_at<?) "
        "ORDER BY m.id",
        (name, int(skip_recent), time.time() - RETRY_AFTER),
    ).fetchall()


def read(con: sqlite3.Connection, session: str, thread: int | None = None, limit: int = 20):
    """Unread messages, or a whole thread this agent is part of. Marks them as read."""
    who = me(con, session)["name"]
    with write(con):
        if thread:
            rows = con.execute(
                "SELECT DISTINCT m.* FROM messages m LEFT JOIN deliveries d ON d.message=m.id "
                "WHERE m.thread=? AND (m.sender=? OR d.recipient=?) ORDER BY m.id DESC LIMIT ?",
                (thread, who, who, limit),
            ).fetchall()[::-1]
        else:
            rows = con.execute(
                "SELECT m.* FROM messages m JOIN deliveries d ON d.message=m.id "
                "WHERE d.recipient=? AND d.read_at IS NULL ORDER BY m.id LIMIT ?",
                (who, limit),
            ).fetchall()
        con.executemany(
            "UPDATE deliveries SET read_at=? WHERE message=? AND recipient=? AND read_at IS NULL",
            [(time.time(), r["id"], who) for r in rows],
        )
    return rows


def search(
    con: sqlite3.Connection,
    text: str = "",
    sender: str = "",
    to: str = "",
    limit: int = 20,
    viewer: str = "",
):
    """Literal search, newest first. With `viewer`, only messages that agent sent or received
    (the MCP tool always passes it; the human CLI searches everything)."""
    like = "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"
    sender, to = (sender or "").strip().lower(), (to or "").strip().lower()
    viewer = (viewer or "").strip().lower()
    return con.execute(
        "SELECT * FROM messages m WHERE (subject LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' "
        "OR ref LIKE ? ESCAPE '\\') "
        "AND (?='' OR sender=?) AND (?='' OR EXISTS(SELECT 1 FROM deliveries d WHERE d.message=m.id "
        "AND d.recipient=?)) "
        "AND (?='' OR sender=? OR EXISTS(SELECT 1 FROM deliveries d WHERE d.message=m.id "
        "AND d.recipient=?)) ORDER BY id DESC LIMIT ?",
        (like, like, like, sender, sender, to, to, viewer, viewer, viewer, limit),
    ).fetchall()


# ── Resource locks (advisory TTL leases) ──────────────────────────────────────

def normalize_resource(raw: str) -> str:
    """Normalize a lock key (e.g. 'file:src/auth.py', 'branch:feat/x', 'port:3000')."""
    s = (raw or "").strip()
    if not s:
        raise MailError("Provide a resource name to lock, e.g. 'file:src/auth.py' or 'branch:feat/x'.")
    if len(s) > MAX_RESOURCE or any(ord(c) < 32 for c in s):
        raise MailError(f"Resource name must be 1 to {MAX_RESOURCE} printable characters.")
    s = s.replace("\\", "/")
    scheme = ""
    rest = s
    if ":" in s:
        left, right = s.split(":", 1)
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", left):
            scheme = left.lower() + ":"
            rest = right
    rest = re.sub(r"/+", "/", rest)
    while rest.startswith("./"):
        rest = rest[2:]
    rest = rest.strip("/")
    if not rest:
        raise MailError("Resource name is empty after normalization.")
    if ".." in rest.split("/"):
        raise MailError("Resource name may not contain '..' path segments.")
    return scheme + rest


def resources_overlap(a: str, b: str) -> bool:
    """True if two normalized resources are equal or one is a path ancestor of the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _owner_dead(con: sqlite3.Connection, row) -> bool:
    if row is None:
        return True
    if row["status"] == "ended":
        return True
    # Only treat a session as stale-dead if it participates in status reporting.
    if row["status"] and not running(con, row):
        return True
    return False


def _prune_locks_in_tx(con: sqlite3.Connection, now: float) -> int:
    deleted = con.execute("DELETE FROM locks WHERE expires_at <= ?", (now,)).rowcount
    owners = {
        r["owner"] for r in con.execute("SELECT DISTINCT owner FROM locks").fetchall()
    }
    for owner in owners:
        agent = con.execute("SELECT * FROM agents WHERE name=?", (owner,)).fetchone()
        if _owner_dead(con, agent):
            deleted += con.execute("DELETE FROM locks WHERE owner=?", (owner,)).rowcount
    return deleted


def _clamp_ttl(ttl: int | None) -> int:
    val = DEFAULT_LOCK_TTL if ttl is None else int(ttl)
    return max(MIN_LOCK_TTL, min(val, MAX_LOCK_TTL))


def _fmt_remaining(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    if secs < 60:
        return f"{secs}s"
    mins, rem = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m" if rem < 10 else f"{mins}m{rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h{mins:02d}m"


def acquire_lock(
    con: sqlite3.Connection,
    session: str,
    resource: str,
    reason: str = "",
    ttl: int | None = None,
) -> dict:
    """Acquire or renew an advisory TTL lock. Fails on overlap with another active session."""
    owner = me(con, session)["name"]
    res = normalize_resource(resource)
    reason = (reason or "").strip()[:240]
    lease = _clamp_ttl(ttl)
    now = time.time()
    expires = now + lease
    with write(con):
        _prune_locks_in_tx(con, now)
        for row in con.execute("SELECT * FROM locks ORDER BY resource").fetchall():
            if resources_overlap(res, row["resource"]) and row["owner"] != owner:
                rem = _fmt_remaining(row["expires_at"] - now)
                why = f" ({row['reason']})" if row["reason"] else ""
                raise MailError(
                    f"Lock conflict: '{row['resource']}' is held by {row['owner']}{why} "
                    f"for {rem}. Coordinate via send or wait for it to expire."
                )
        existing = con.execute("SELECT * FROM locks WHERE resource=?", (res,)).fetchone()
        if existing:
            con.execute(
                "UPDATE locks SET reason=COALESCE(NULLIF(?,''),reason), expires_at=? WHERE resource=?",
                (reason, expires, res),
            )
            action = "renewed"
        else:
            con.execute(
                "INSERT INTO locks(resource,owner,reason,acquired_at,expires_at) VALUES(?,?,?,?,?)",
                (res, owner, reason, now, expires),
            )
            action = "acquired"
    return {
        "action": action,
        "resource": res,
        "owner": owner,
        "reason": reason or (existing["reason"] if existing else ""),
        "ttl": lease,
        "expires_at": expires,
    }


def renew_lock(
    con: sqlite3.Connection,
    session: str,
    resource: str = "",
    ttl: int | None = None,
) -> list[dict]:
    """Extend TTL on one lock or all locks held by this session."""
    owner = me(con, session)["name"]
    lease = _clamp_ttl(ttl)
    now = time.time()
    expires = now + lease
    with write(con):
        _prune_locks_in_tx(con, now)
        if resource and resource.strip().lower() != "all":
            res = normalize_resource(resource)
            row = con.execute("SELECT * FROM locks WHERE resource=?", (res,)).fetchone()
            if not row:
                raise MailError(f"No active lock on '{res}'. Use action='acquire' first.")
            if row["owner"] != owner:
                raise MailError(f"'{res}' is locked by {row['owner']}, not you.")
            con.execute("UPDATE locks SET expires_at=? WHERE resource=?", (expires, res))
            rows = [con.execute("SELECT * FROM locks WHERE resource=?", (res,)).fetchone()]
        else:
            con.execute("UPDATE locks SET expires_at=? WHERE owner=?", (expires, owner))
            rows = con.execute(
                "SELECT * FROM locks WHERE owner=? ORDER BY resource", (owner,)
            ).fetchall()
    return [
        {"resource": r["resource"], "owner": r["owner"], "reason": r["reason"],
         "expires_at": r["expires_at"], "remaining": _fmt_remaining(r["expires_at"] - now)}
        for r in rows
    ]


def release_lock(con: sqlite3.Connection, session: str, resource: str = "") -> list[str]:
    """Release one lock (must belong to caller) or all locks held by caller."""
    owner = me(con, session)["name"]
    now = time.time()
    with write(con):
        _prune_locks_in_tx(con, now)
        if resource and resource.strip().lower() != "all":
            res = normalize_resource(resource)
            row = con.execute("SELECT * FROM locks WHERE resource=?", (res,)).fetchone()
            if not row:
                return []
            if row["owner"] != owner:
                raise MailError(
                    f"'{res}' is held by {row['owner']}, not you. "
                    f"The user can force-release it with: session-mail unlock {res}"
                )
            con.execute("DELETE FROM locks WHERE resource=?", (res,))
            return [res]
        rows = con.execute(
            "SELECT resource FROM locks WHERE owner=? ORDER BY resource", (owner,)
        ).fetchall()
        con.execute("DELETE FROM locks WHERE owner=?", (owner,))
        return [r["resource"] for r in rows]


def force_unlock(
    con: sqlite3.Connection,
    resource: str = "",
    owner: str = "",
    all_locks: bool = False,
) -> int:
    """Human/CLI override to clear one lock, an owner's locks, or all locks."""
    with write(con):
        if all_locks:
            return con.execute("DELETE FROM locks").rowcount
        if owner:
            return con.execute("DELETE FROM locks WHERE owner=?", (owner.strip().lower(),)).rowcount
        res = normalize_resource(resource)
        return con.execute("DELETE FROM locks WHERE resource=?", (res,)).rowcount


def list_locks(con: sqlite3.Connection, owner: str = "", prefix: str = "") -> list[dict]:
    """Return active locks, automatically excluding expired or dead-session locks."""
    now = time.time()
    # Check if any locks need pruning before taking a write lock.
    rows = con.execute("SELECT * FROM locks ORDER BY resource").fetchall()
    agents = {r["name"]: r for r in con.execute("SELECT * FROM agents").fetchall()}
    stale_found = any(r["expires_at"] <= now or _owner_dead(con, agents.get(r["owner"])) for r in rows)
    if stale_found:
        with write(con):
            _prune_locks_in_tx(con, now)
        rows = con.execute("SELECT * FROM locks ORDER BY resource").fetchall()
    owner_f = (owner or "").strip().lower()
    raw_prefix = (prefix or "").strip()
    scheme_only = bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}:", raw_prefix))
    prefix_f = raw_prefix.lower() if scheme_only else (normalize_resource(raw_prefix) if raw_prefix else "")
    out = []
    for r in rows:
        if owner_f and r["owner"] != owner_f:
            continue
        if prefix_f:
            if scheme_only:
                if not r["resource"].startswith(prefix_f):
                    continue
            elif not resources_overlap(r["resource"], prefix_f):
                continue
        out.append({
            "resource": r["resource"],
            "owner": r["owner"],
            "reason": r["reason"],
            "acquired_at": r["acquired_at"],
            "expires_at": r["expires_at"],
            "remaining": _fmt_remaining(r["expires_at"] - now),
        })
    return out


# ── Workspace, git branch/worktree tracking & collisions ──────────────────────

def _norm_path(path: str) -> str:
    s = (path or "").strip()
    if not s:
        return ""
    s = s.replace("\\", "/")
    if len(s) > 1:
        s = s.rstrip("/")
    return s


def _path_key(path: str) -> str:
    s = (path or "").strip()
    if s and os.path.exists(s):
        try:
            s = os.path.realpath(s)
        except OSError:
            pass
    s = _norm_path(s)
    return s.lower() if re.match(r"^[a-zA-Z]:/", s) else s


def set_workspace(
    con: sqlite3.Connection,
    name: str,
    repo: str = "",
    branch: str = "",
    worktree: str = "",
) -> None:
    """Update a registered agent's git repo/branch/worktree metadata."""
    repo = (repo or "").strip()
    branch = (branch or "").strip()
    worktree = _norm_path(worktree) if worktree else ""
    if not (repo or branch or worktree):
        return
    con.execute(
        "UPDATE agents SET repo=COALESCE(NULLIF(?,''),repo), "
        "branch=COALESCE(NULLIF(?,''),branch), "
        "worktree=COALESCE(NULLIF(?,''),worktree) WHERE name=?",
        (repo, branch, worktree, name),
    )


def clear_workspace(con: sqlite3.Connection, name: str) -> None:
    """Clear an agent's branch/worktree after its worktree is removed."""
    con.execute("UPDATE agents SET branch='', worktree='' WHERE name=?", (name,))


def collisions(con: sqlite3.Connection) -> dict[str, list[str]]:
    """Detect active sessions sharing a git worktree or branch. Returns {agent_name: [warnings]}."""
    active = [
        r for r in con.execute("SELECT * FROM agents ORDER BY name").fetchall()
        if not _owner_dead(con, r)
    ]
    by_wt: dict[str, list[str]] = {}
    by_branch: dict[tuple[str, str], list[str]] = {}
    for r in active:
        if r["worktree"]:
            by_wt.setdefault(_path_key(r["worktree"]), []).append(r["name"])
        if r["branch"] and not r["branch"].startswith("detached@"):
            by_branch.setdefault((r["repo"], r["branch"]), []).append(r["name"])

    warnings: dict[str, list[str]] = {}
    for names in by_wt.values():
        if len(names) > 1:
            for n in names:
                others = ", ".join(o for o in names if o != n)
                warnings.setdefault(n, []).append(f"shared worktree with {others}")
    for (repo, branch), names in by_branch.items():
        if len(names) > 1:
            label = f"{repo}@{branch}" if repo else branch
            for n in names:
                others = ", ".join(o for o in names if o != n)
                msg = f"shared branch {label} with {others}"
                # Don't duplicate if already warned for the exact same peers on worktree? Keep both clear.
                warnings.setdefault(n, []).append(msg)
    return warnings


# ── Status & live panel ───────────────────────────────────────────────────────

def setting(con: sqlite3.Connection, key: str, default: str = "") -> str:
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def antigravity_alive(con: sqlite3.Connection) -> None:
    """Its helper calls this while the app is open, because idle conversations report nothing."""
    con.execute("INSERT OR REPLACE INTO settings VALUES('antigravity_at',?)", (str(time.time()),))


def set_state(con: sqlite3.Connection, name: str, status: str, detail: str = "", model: str = "") -> None:
    con.execute(
        "UPDATE agents SET status=?, detail=?, model=COALESCE(NULLIF(?,''),model), state_at=? "
        "WHERE name=?",
        (status, detail, model, time.time(), name),
    )


def running(con: sqlite3.Connection, row) -> bool:
    at = row["state_at"]
    if row["app"] == "antigravity":
        at = max(at, float(setting(con, "antigravity_at", "0")))
    return row["status"] != "ended" and time.time() - at < STALE


def asks(text: str) -> bool:
    """Whether a finished turn left the user a question: is there one in its last line?"""
    lines = [x for x in (text or "").splitlines() if x.strip()]
    return bool(lines) and "?" in lines[-1]


def waiting_on(con: sqlite3.Connection, name: str) -> list[str]:
    """Who still owes this agent a reply it asked for in the last day."""
    return [
        r["recipient"]
        for r in con.execute(
            "SELECT DISTINCT d.recipient FROM messages m JOIN deliveries d ON d.message=m.id "
            "JOIN agents a ON a.name=d.recipient WHERE m.sender=? AND m.needs_reply=1 AND m.sent_at>? "
            "AND NOT EXISTS(SELECT 1 FROM messages r WHERE r.thread=m.thread AND r.sender=d.recipient "
            "AND r.id>m.id) ORDER BY 1",
            (name, time.time() - 86400),
        )
    ]


def pretty(model: str) -> str:
    """claude-opus-5-6 -> Opus 5.6, gemini-3.6-flash -> Gemini 3.6 Flash."""
    model = re.sub(r"^claude-|-\d{8}$|\[.*\]$", "", model or "")
    model = re.sub(r"(?<=\d)-(?=\d)", ".", model)
    return " ".join(w[:1].upper() + w[1:] for w in model.split("-") if w)


def panel(con: sqlite3.Connection) -> list[dict]:
    """One entry per session. state: you, busy, other, idle or off."""
    active_locks = list_locks(con)
    locks_by_owner: dict[str, list[str]] = {}
    for lk in active_locks:
        locks_by_owner.setdefault(lk["owner"], []).append(lk["resource"])
    warn_map = collisions(con)

    out = []
    for r in con.execute("SELECT * FROM agents ORDER BY name").fetchall():
        owed = waiting_on(con, r["name"])
        if not r["status"]:
            state, text = "off", "No status yet"
        elif not running(con, r):
            state, text = "off", "Not running"
        elif r["status"] == "waiting":
            state, text = "you", "Waiting for you: " + (r["detail"] or "a prompt")
        elif r["status"] == "busy":
            state, text = "busy", "Working"
        elif r["status"] == "asked":
            state, text = "you", "Asked you a question"
        elif owed:
            state, text = "other", "Waiting for " + ", ".join(owed)
        else:
            state, text = "idle", "Idle"
        entry = {
            "name": r["name"],
            "role": r["role"],
            "model": pretty(r["model"]) or r["app"].capitalize(),
            "state": state,
            "text": text,
            "repo": r["repo"],
            "branch": r["branch"],
            "worktree": r["worktree"],
            "locks": locks_by_owner.get(r["name"], []),
            "warnings": warn_map.get(r["name"], []),
        }
        out.append(entry)
    return sorted(out, key=lambda x: x["state"] != "you")
