"""Platform-aware adapter generator, installer, and diagnostics (`session-mail install` / `doctor`)."""
from __future__ import annotations

import json
import os
import platform
import shlex
import shutil
import stat
import sys
from importlib import resources

from session_mail import __version__, store


def is_wsl() -> bool:
    if os.name != "posix":
        return False
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/version", encoding="utf-8", errors="ignore") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def detect_command(wsl_distro: str | None = None) -> list[str]:
    """Build the command prefix used by plugins to invoke session-mail."""
    exe = shutil.which("session-mail")
    if wsl_distro:
        inner = exe or "session-mail"
        return ["wsl.exe", "-d", wsl_distro, "--", inner]
    if exe:
        # Prefer bare command name when installed on standard PATH (avoids spaces/slashes across shells).
        if sys.prefix == sys.base_prefix:
            return ["session-mail"]
        return [exe]
    return [sys.executable, "-m", "session_mail"]


def _bash_cmd(cmd: list[str], extra: list[str], msys_prefix: bool = False) -> str:
    """Format a command line for sh / Git Bash (used by Claude Code hooks)."""
    parts = [p.replace("\\", "/") for p in (*cmd, *extra)]
    rendered = " ".join(shlex.quote(p) if (" " in p or not p) else p for p in parts)
    return ("MSYS_NO_PATHCONV=1 " + rendered) if msys_prefix else rendered


def _native_cmd(cmd: list[str], extra: list[str], target_os: str) -> str:
    """Format a command line for the target OS shell (used by Antigravity hooks)."""
    parts = [*cmd, *extra]
    if target_os == "windows":
        return " ".join(f'"{p}"' if (" " in p or not p) else p for p in parts)
    return " ".join(shlex.quote(p) if (" " in p or not p) else p for p in parts)


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _build_tokens(cmd: list[str], target_os: str, wsl_distro: str | None = None) -> dict[str, str]:
    msys = bool(wsl_distro) or target_os == "windows"
    ps_exe = _ps_quote(cmd[0])
    ps_args = ", ".join(_ps_quote(a) for a in cmd[1:])
    sh_cmd = " ".join(shlex.quote(p) for p in cmd)

    return {
        "{{VERSION}}": __version__,
        "{{MCP_COMMAND}}": json.dumps(cmd[0]),
        "{{MCP_ARGS_CLAUDE}}": json.dumps([*cmd[1:], "serve", "--app", "claude"]),
        "{{MCP_ARGS_ANTIGRAVITY}}": json.dumps([*cmd[1:], "serve", "--app", "antigravity"]),
        "{{HOOK_CLAUDE}}": json.dumps(_bash_cmd(cmd, ["hook", "claude"], msys_prefix=msys)),
        "{{HOOK_WAIT_CLAUDE}}": json.dumps(_bash_cmd(cmd, ["hook", "wait-claude"], msys_prefix=msys)),
        "{{HOOK_ANTIGRAVITY}}": json.dumps(_native_cmd(cmd, ["hook", "antigravity"], target_os=target_os)),
        "{{MAIL_ARRAY_TS}}": json.dumps(cmd),
        "{{PS_EXE}}": ps_exe,
        "{{PS_PREFIX_ARGS}}": ps_args,
        "{{SH_CMD}}": sh_cmd,
    }


def _render(text: str, tokens: dict[str, str]) -> str:
    out = text
    for k, v in tokens.items():
        out = out.replace(k, v)
    return out


def _read_asset(*parts: str) -> str:
    ref = resources.files("session_mail.assets")
    for p in parts:
        ref = ref.joinpath(p)
    return ref.read_text(encoding="utf-8")


def render_claude_files(cmd: list[str], target_os: str = "linux", wsl_distro: str | None = None) -> dict[str, str]:
    tokens = _build_tokens(cmd, target_os=target_os, wsl_distro=wsl_distro)
    return {
        ".claude-plugin/plugin.json": _render(_read_asset("adapters", "claude", ".claude-plugin", "plugin.json"), tokens),
        ".mcp.json": _render(_read_asset("adapters", "claude", ".mcp.json"), tokens),
        "hooks/hooks.json": _render(_read_asset("adapters", "claude", "hooks", "hooks.json"), tokens),
        "hooks/register.tsx": _render(_read_asset("adapters", "claude", "hooks", "register.tsx"), tokens),
        "types/index.d.ts": _render(_read_asset("adapters", "claude", "types", "index.d.ts"), tokens),
    }


def render_antigravity_files(
    cmd: list[str],
    target_os: str = "windows",
    wsl_distro: str | None = None,
) -> dict[str, str]:
    tokens = _build_tokens(cmd, target_os=target_os, wsl_distro=wsl_distro)
    is_win = target_os == "windows" or bool(wsl_distro)
    if is_win:
        sidecar = {
            "command": "powershell.exe",
            "args": ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "wake.ps1"],
            "restart_policy": "always",
            "display_name": "Session Mail wake-ups",
            "description": "Tells a registered conversation when another session needs a reply.",
        }
        wake_name = "sidecars/session_mail_wake/wake.ps1"
        wake_body = _render(_read_asset("adapters", "antigravity", "sidecars", "session_mail_wake", "wake.ps1"), tokens)
    else:
        sidecar = {
            "command": "/bin/sh",
            "args": ["wake.sh"],
            "restart_policy": "always",
            "display_name": "Session Mail wake-ups",
            "description": "Tells a registered conversation when another session needs a reply.",
        }
        wake_name = "sidecars/session_mail_wake/wake.sh"
        wake_body = _render(_read_asset("adapters", "antigravity", "sidecars", "session_mail_wake", "wake.sh"), tokens)

    return {
        "plugin.json": _render(_read_asset("adapters", "antigravity", "plugin.json"), tokens),
        "mcp_config.json": _render(_read_asset("adapters", "antigravity", "mcp_config.json"), tokens),
        "hooks.json": _render(_read_asset("adapters", "antigravity", "hooks.json"), tokens),
        "assets/logo.svg": _read_asset("adapters", "antigravity", "assets", "logo.svg"),
        "sidecars/session_mail_wake/sidecar.json": json.dumps(sidecar, indent=2) + "\n",
        wake_name: wake_body,
    }


def render_generic_mcp(cmd: list[str], app: str = "generic") -> str:
    cfg = {
        "mcpServers": {
            "session-mail": {
                "command": cmd[0],
                "args": [*cmd[1:], "serve", "--app", app],
            }
        }
    }
    return json.dumps(cfg, indent=2)


def _write_tree(root: str, files: dict[str, str], dry_run: bool = False) -> list[str]:
    written = []
    for rel, content in files.items():
        dest = os.path.join(root, *rel.split("/"))
        written.append(dest)
        if dry_run:
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        if dest.endswith(".sh") and os.name == "posix":
            os.chmod(dest, os.stat(dest).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return written


def default_homes(windows_home: str | None = None) -> tuple[str, str]:
    """Return (claude_plugin_dir, antigravity_plugin_dir)."""
    home = os.path.expanduser(windows_home) if windows_home else os.path.expanduser("~")
    claude_dir = os.path.join(home, ".claude", "skills", "session-mail")
    agy_dir = os.path.join(home, ".gemini", "config", "plugins", "session-mail")
    return claude_dir, agy_dir


def install(
    claude: bool = False,
    antigravity: bool = False,
    generic: bool = False,
    app: str = "generic",
    wsl_distro: str | None = None,
    windows_home: str | None = None,
    claude_dir: str | None = None,
    antigravity_dir: str | None = None,
    cmd_override: list[str] | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Generate and install adapter files for the requested clients. Returns status lines."""
    if not (claude or antigravity or generic):
        claude = antigravity = True

    if wsl_distro is None and windows_home and is_wsl():
        wsl_distro = os.environ.get("WSL_DISTRO_NAME")

    target_os = (
        "windows"
        if (os.name == "nt" or windows_home or wsl_distro)
        else ("macos" if sys.platform == "darwin" else "linux")
    )
    cmd = cmd_override or detect_command(wsl_distro=wsl_distro)
    def_claude, def_agy = default_homes(windows_home=windows_home)
    lines: list[str] = []

    if claude:
        dest = os.path.expanduser(claude_dir or def_claude)
        files = render_claude_files(cmd, target_os=target_os, wsl_distro=wsl_distro)
        paths = _write_tree(dest, files, dry_run=dry_run)
        tag = "[dry-run] " if dry_run else ""
        lines.append(f"{tag}Claude Code plugin (Session Mail) -> {dest} ({len(paths)} files)")
        lines.append("  Next: run /reload-plugins in Claude Code (or restart it if tools changed). Open pane with /session-mail.")

    if antigravity:
        dest = os.path.expanduser(antigravity_dir or def_agy)
        files = render_antigravity_files(cmd, target_os=target_os, wsl_distro=wsl_distro)
        paths = _write_tree(dest, files, dry_run=dry_run)
        tag = "[dry-run] " if dry_run else ""
        lines.append(f"{tag}Antigravity plugin (Session Mail) -> {dest} ({len(paths)} files)")
        lines.append("  Next: restart Antigravity to load the Session Mail plugin and panel.")

    if generic:
        lines.append(f"Generic MCP config (--app {app}) — paste into Cursor, Windsurf, Codex, or Gemini CLI:")
        lines.append(render_generic_mcp(cmd, app=app))

    return lines


def doctor() -> list[str]:
    """Run local environment and mailbox health checks."""
    out = [
        f"session-mail {__version__}",
        f"Python:   {platform.python_version()} ({sys.executable})",
        f"OS:       {platform.system()} {platform.release()}" + (" (WSL)" if is_wsl() else ""),
        f"git:      {shutil.which('git') or 'NOT FOUND'}",
    ]
    path = store.db_path()
    out.append(f"DB path:  {path}")
    con = store.connect()
    try:
        ver = con.execute("PRAGMA user_version").fetchone()[0]
        mode = con.execute("PRAGMA journal_mode").fetchone()[0]
        agents = con.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        msgs = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        locks = store.list_locks(con)
        warns = store.collisions(con)
        out.append(f"SQLite:   schema v{ver}, journal={mode}, sessions={agents}, messages={msgs}, active_locks={len(locks)}")
        out.append(f"Wake-ups: {'PAUSED' if store.paused(con) else 'on'}")
        if os.name == "posix" and os.path.exists(path):
            perm = oct(os.stat(path).st_mode & 0o777)
            out.append(f"DB perms: {perm}")
        if warns:
            out.append("Collisions:")
            for n, ws in warns.items():
                out.append(f"  - {n}: {'; '.join(ws)}")
    finally:
        con.close()

    c_dir, a_dir = default_homes()
    out.append(f"Claude plugin:      {'installed' if os.path.exists(os.path.join(c_dir, '.mcp.json')) else 'not installed'} ({c_dir})")
    out.append(f"Antigravity plugin: {'installed' if os.path.exists(os.path.join(a_dir, 'plugin.json')) else 'not installed'} ({a_dir})")
    return out
