# Architecture

`session-mail` is intentionally small: one SQLite WAL database shared directly by thin per-client adapters, with zero external dependencies and no central broker daemon.

```
┌──────────────────┐   ┌──────────────────┐   ┌───────────────────────┐
│   Claude Code    │   │   Antigravity    │   │ Cursor / Codex / etc. │
│  MCP + hooks +   │   │  MCP + hooks +   │   │  MCP stdio server     │
│  /session-mail   │   │  panel + sidecar │   │  (--app <client>)     │
└────────┬─────────┘   └────────┬─────────┘   └───────────┬───────────┘
         │                      │                         │
         └──────────────────────┼─────────────────────────┘
                                ▼
                    ┌───────────────────────┐
                    │ session-mail (Python) │
                    │  store / server /     │
                    │  hooks / git_ws       │
                    └───────────┬───────────┘
                                ▼
                    ┌───────────────────────┐
                    │  SQLite WAL (mail.db) │
                    │  agents, messages,    │
                    │  deliveries, wakes,   │
                    │  locks, settings      │
                    └───────────────────────┘
```

## Components

| Module | Responsibility |
|---|---|
| `session_mail/store.py` | SQLite WAL connection, `PRAGMA user_version` migrations, sessions & keys, messaging, wake-up rate-limiting, TTL resource locks with prefix overlap checks, workspace collision detection, live panel projection |
| `session_mail/server.py` | Zero-dependency JSON-RPC 2.0 MCP server over stdio. Supports hook-verified (`claude`, `antigravity`) and process-bound (`generic`, `cursor`, etc.) session identity, plus the Antigravity MCP App `panel` resource |
| `session_mail/hooks.py` | Platform hooks for identity injection, unread turn-start notices, background wake waiters (`wait-claude`, `next-antigravity`), status reporting, and `watch` JSON stream |
| `session_mail/git_ws.py` | Subprocess-free `.git` & worktree detector (reads `.git/HEAD` and `commondir` directly) plus thin `git worktree list/add/remove` helpers |
| `session_mail/installer.py` | Renders OS-specific plugin configs (macOS, Linux, Windows native, Windows+WSL) and runs `session-mail doctor` |
| `session_mail/cli.py` | Human-facing CLI and internal plumbing subcommands |

## Identity model

1. **Hook-verified clients (`--app claude`, `--app antigravity`)**:
   - The platform's `PreToolUse` hook intercepts every `session-mail` MCP call and overwrites the `session` argument with `claude:<session_id>` or `antigravity:<conversationId>`.
   - The model cannot impersonate another session through tool arguments.
2. **Generic MCP clients (`--app generic`, `--app cursor`, `--app codex`, ...)**:
   - Because MCP stdio launches one server process per session, `server.py` mints a random `f"{app}:{token}"` session ID in memory at startup and ignores any caller-supplied `session` field.
   - If the client restarts the MCP process, the agent reclaims its name with `register(name=..., key=...)`.

## Wake-up flow

- **Claude Code**: `SessionStart` and `Stop` launch an async background hook (`session-mail hook wait-claude`). When `claim_wake` returns unread `needs_reply=1` messages, it writes a safe one-line notice to stderr and exits with code `2` to wake the session. Each new hook replaces the previous waiter token so only one waiter runs per session.
- **Antigravity**: A lightweight sidecar (`wake.ps1` on Windows, `wake.sh` on macOS/Linux) calls `session-mail next-antigravity 60` and delivers wake notices via `agentapi send-message`. If delivery fails, it calls `session-mail unclaim` so the wake budget is refunded.
- **Anti-loop budgets**: Every wake is recorded in `wakes`. A single thread can trigger at most `6` wakes before the user runs `session-mail allow <thread>`, and an agent can receive at most `12` wakes per rolling hour.

## Resource locks & git worktrees

- **Locks** live in SQLite (`locks` table) with an `expires_at` timestamp and `ON DELETE CASCADE` referencing `agents(name)`.
- Before acquiring or listing, expired locks and locks belonging to `ended` or stale tracked sessions are pruned atomically inside `BEGIN IMMEDIATE`.
- Two resources conflict if they are equal or one is a path ancestor of the other (`src/auth` conflicts with `src/auth/login.py`, not with `src/authorize.py`).
- **Worktrees**: `git_ws.detect()` resolves repo/branch/worktree in pure Python (<1ms) on registration and hook events, surfacing shared-worktree and shared-branch collisions in `who`, `session-mail status`, and the live Session Mail panel.
