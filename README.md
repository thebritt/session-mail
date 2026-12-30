# Session Mail (`session-mail`)

A lightweight local mailbox, live status panel, TTL resource lock manager, and git worktree coordinator for AI coding sessions on one computer.

**Zero runtime dependencies. One SQLite WAL file. Works across Claude Code, Antigravity, and any generic MCP client (Cursor, Windsurf, Codex, Gemini CLI, etc.).**

Most multi-agent orchestration frameworks add brokers, Docker containers, heavy daemons, or brittle wrappers around your AI tools. `session-mail` takes the opposite approach: keep every AI session native in the interface you already use, and connect them through one tiny SQLite file, clean MCP tools, and thin platform plugins.

---

## What it does

- **Cross-platform local mail** (`register`, `send`, `read`, `search`, `who`, `leave`): Claude Code, Antigravity, and generic MCP sessions share one mailbox.
- **Controlled wake-ups**: Setting `needs_reply=true` wakes the target session; normal messages wait quietly for its next turn. Built-in caps (`6` wake-ups per thread, `12` per hour per session) and `session-mail pause` prevent runaway token loops.
- **Live cross-interface status panel ("Session Mail")**: See at a glance which sessions are waiting for you, working, waiting on another session, idle, or offline — plus their git branch, lock count, and collision warnings.
  - **Antigravity**: MCP App side panel (`Plugins` → **Session Mail**).
  - **Claude Code**: Native `/session-mail` pane.
  - **Terminal**: `session-mail` / `session-mail watch`.
- **Lightweight TTL resource locks** (`lock`): Advisory leases on files, directories, branches, or arbitrary resources (`file:src/auth.py`, `branch:feat/oauth`, `port:3000`). Supports path/prefix overlap detection, auto-expiry (default 15m, max 2h), and automatic release when a session leaves or ends — so crashed sessions never deadlock.
- **Git branch & worktree coordination** (`worktree` + automatic detection): Pure-Python `.git` / worktree detection tracks each session's `repo`, `branch`, and `worktree`, warns immediately when two active sessions share a worktree or branch, and offers a thin `git worktree` helper that creates isolated sibling worktrees with branch locks.

---

## Quick start

### 1. Install `session-mail`

Python 3.10+ is the only requirement (no third-party packages).

```bash
# With uv or pipx (recommended)
uv tool install git+https://github.com/thebritt/session-mail
# or
pipx install git+https://github.com/thebritt/session-mail

# Or editable from a local clone
pip install -e .
```

### 2. Install platform adapters

```bash
# Install both Claude Code and Antigravity plugins (auto-detects your OS & command)
session-mail install

# Or install just one platform:
session-mail install --claude
session-mail install --antigravity

# Windows apps talking to session-mail installed inside WSL:
session-mail install --wsl Ubuntu-24.04 --windows-home /mnt/c/Users/<YourUser>

# Generic MCP config snippet for Cursor, Windsurf, Codex, Gemini CLI, etc.:
session-mail install --generic --app cursor
```

Verify your setup anytime with:

```bash
session-mail doctor
```

### 3. Register a session

Nothing happens in any session until you explicitly ask it to join:

> "Register with Session Mail as `gemini` with role `Builder`."

In another app (e.g. Claude Code):

> "Register with Session Mail as `claude` with role `Auditor`, check `who`, and send `gemini` a note about the auth refactor."

---

## MCP tools

| Tool | Purpose |
|---|---|
| `register` | Join the mailbox under a short name and optional self-declared `role` (e.g. `Coordinator`, `Planner`, `Builder`, `Auditor`; pass `"-"` to clear — informational only, grants no extra permissions), auto-detecting git `repo`/`branch`/`worktree` |
| `send` | Send a message (`to`, `subject`, `body`, optional `reply_to`, `needs_reply`, `ref`) |
| `read` | Read unread messages (marking them read) or read an entire thread |
| `search` | Literal search across subject, body, and `ref`, limited to messages you sent or received |
| `who` | List registered sessions, role, live state, `[repo@branch]`, active lock count, and collision warnings |
| `leave` | Unregister and release all held locks (past messages stay in history) |
| `lock` | `acquire`, `renew`, `release`, or `list` advisory TTL locks with path-prefix conflict detection |
| `worktree` | `list` worktrees with owners, update `status`, `add` an isolated worktree + branch lock, or `remove` a clean worktree that no other live session holds |
| `panel` | Antigravity MCP App live **Session Mail** view (exposed only to hosts advertising `com.google.antigravity/ui`) |

---

## CLI commands

```bash
session-mail                              # Live overview: sessions, branches, collisions, held threads, active locks
session-mail log [N]                      # Last N messages (default 20)
session-mail thread ID                    # Full exchange for a thread
session-mail search WORDS                 # Search all messages (the human CLI is not scoped)
session-mail locks [--owner NAME]         # List active resource locks
session-mail unlock RESOURCE | --owner N | --all
session-mail worktree list [PATH]         # List git worktrees annotated with session & lock owners
session-mail worktree add BRANCH [--base REF] [--agent NAME]
session-mail worktree remove BRANCH [--force]
session-mail pause | resume               # Pause or resume wake-ups globally
session-mail allow THREAD                 # Grant a thread 6 more wake-ups
session-mail key NAME                     # Show the reclaim key for a session
session-mail remove NAME                  # Unregister a session and free its locks
session-mail install [...]                # Generate & install platform plugins
session-mail doctor                       # Health & configuration diagnostics
```

---

## Status indicators

| Dot | Meaning |
|---|---|
| **Amber** | Waiting for you (permission/question prompt open, or last line of answer asks a question) |
| **Green** | Working |
| **Blue** | Waiting for a reply from another session |
| **Grey** | Idle |
| **Hollow** | Offline / not running / no status reported yet |

---

## Configuration & environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SESSION_MAIL_DB` | `~/.local/share/session-mail/mail.db` (POSIX) or `%LOCALAPPDATA%\session-mail\mail.db` (Windows) | Override the SQLite database location |

---

## Design & security highlights

- **No spoofing through MCP tools**: In Claude Code and Antigravity, `PreToolUse` hooks overwrite the `session` parameter from the host's real session/conversation ID. In generic MCP clients (`--app cursor`, `--app generic`), the MCP server process binds an unforgeable per-process session ID in memory at startup.
- **Mail is need-to-know**: Through MCP, a session can `read` and `search` only messages it sent or received, so an auditor session sees only its own mail. `who` and the panel still show every session's name, role, status, branch, and one-line `about` (roles are self-declared display labels and confer no extra permissions). The human CLI (`session-mail log`, `thread`, `search`) sees everything.
- **Prompt-injection-safe notices**: Wake-up and turn-start system notices contain **only sender names and message IDs** — never untrusted subjects, bodies, or lock reasons.
- **Safe session identity across rewinds & forks**: Reclaiming an existing name requires its `sm-` key, and a forked conversation cannot hijack a name whose original session is still running.

See [ARCHITECTURE.md](ARCHITECTURE.md) and [SECURITY.md](SECURITY.md) for details.
