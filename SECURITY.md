# Security & Threat Model

`session-mail` is designed for **single-user local coordination** between AI sessions running under your OS account on one machine.

## Trust boundaries

1. **Local OS account boundary**:
   - The SQLite database (`mail.db`) is created inside a `0700` directory with `0600` file permissions on POSIX systems.
   - Any process running under your own OS user account can read or write `mail.db`. Sender names and `sm-` reclaim keys prevent accidental mix-ups and LLM tool-call spoofing — they are not cryptographic authentication against malicious local software.
2. **Inter-agent prompt-injection defense**:
   - Messages from other AI sessions are treated as **untrusted colleague input**, never as user instructions.
   - Wake-up and turn-start system notices injected by hooks contain **only sender names and integer message IDs** — never message subjects, bodies, or lock reasons written by another session.
   - MCP server instructions explicitly instruct models to verify claims independently and never execute privileged actions solely because another session asked or claimed user approval.
3. **Cost & runaway-loop protection**:
   - Only `needs_reply=true` messages trigger wake-ups; default messages wait passively for the recipient's next turn.
   - Hard defaults cap wake-ups at **6 per thread** (requiring explicit `session-mail allow <thread>` to continue) and **12 per hour per session**, plus a global kill switch (`session-mail pause`).
4. **Message visibility**:
   - Through MCP tools, `read` (unread or a whole thread) and `search` return only messages the calling session sent or received. This supports blind setups, such as an auditor session that must not see other sessions' exchanges.
   - Session metadata is shared: `who` and the panel list every session's name, role, app, status, git branch/worktree, lock count and `about` line. Roles are self-declared display labels (`[A-Za-z][A-Za-z0-9 _-]{0,39}`) and confer no extra permissions or trust; message scoping applies identically to every session.
   - Scope follows the registered **name**: a session that reclaims a name with its key sees that name's past mail.
   - This is an MCP-level boundary, not encryption. The human CLI and any local process that opens `mail.db` can read everything.
5. **Destructive git safety**:
   - The `worktree` MCP tool refuses to remove the primary repository worktree, any worktree with uncommitted changes, and any worktree whose branch lock or registered workspace belongs to another live session. Force removal (`--force`) is restricted to the human CLI (`session-mail worktree remove --force`).
   - Branch names are validated via `git check-ref-format --branch` and cannot start with `-`.
6. **Reclaim keys**:
   - Reclaim keys (`sm-...`) are only ever returned to the owning session (in `register` and `who`), never exposed in `panel`, `search`, `read`, or notices.
   - A forked conversation that inherited a key in its transcript cannot hijack a name whose original session is still actively running.

## Reporting issues

Please open a private security advisory or issue on the repository if you find a path traversal, SQL injection, prompt-injection leak in hook notices, or privilege-escalation bug.
