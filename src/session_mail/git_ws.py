"""Lightweight git repo/branch/worktree detection (pure Python) and thin worktree helpers."""
from __future__ import annotations

import os
import re
import subprocess
from typing import Callable

from session_mail.store import MailError


def to_local_path(path: str) -> str:
    """Translate Windows C:\\... paths to /mnt/c/... when running under WSL."""
    if not path:
        return ""
    if os.name == "posix":
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
        if m:
            candidate = f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
            if os.path.exists(f"/mnt/{m.group(1).lower()}"):
                return candidate
    return path


def _norm(path: str) -> str:
    return os.path.realpath(path).replace("\\", "/").rstrip("/")


def _read_head(gitdir: str) -> str:
    try:
        with open(os.path.join(gitdir, "HEAD"), encoding="utf-8", errors="replace") as f:
            head = f.readline().strip()
    except OSError:
        return ""
    if head.startswith("ref: "):
        ref = head[5:].strip()
        return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", head):
        return f"detached@{head[:7]}"
    return ""


def _resolve_repo_name(worktree: str, gitdir: str) -> str:
    commondir_file = os.path.join(gitdir, "commondir")
    if os.path.isfile(commondir_file):
        try:
            with open(commondir_file, encoding="utf-8", errors="replace") as f:
                rel = f.readline().strip()
            if rel:
                common = os.path.normpath(os.path.join(gitdir, rel))
                parent = os.path.dirname(common) if os.path.basename(common) == ".git" else common
                name = os.path.basename(parent.rstrip("/\\"))
                if name:
                    return name
        except OSError:
            pass
    return os.path.basename(worktree.rstrip("/\\"))


def detect(path: str | None = None) -> dict[str, str]:
    """Fast, subprocess-free git repo, branch, and worktree detection from a directory or file path."""
    if not path:
        return {"repo": "", "branch": "", "worktree": ""}
    cur = to_local_path(path)
    if not os.path.exists(cur):
        return {"repo": "", "branch": "", "worktree": ""}
    cur = os.path.realpath(cur if os.path.isdir(cur) else os.path.dirname(cur))

    while True:
        dot_git = os.path.join(cur, ".git")
        if os.path.isdir(dot_git):
            return {
                "repo": os.path.basename(cur.rstrip("/\\")),
                "branch": _read_head(dot_git),
                "worktree": _norm(cur),
            }
        if os.path.isfile(dot_git):
            try:
                with open(dot_git, encoding="utf-8", errors="replace") as f:
                    line = f.readline().strip()
            except OSError:
                return {"repo": "", "branch": "", "worktree": ""}
            if line.startswith("gitdir:"):
                raw = line[len("gitdir:"):].strip()
                gitdir = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(cur, raw))
                return {
                    "repo": _resolve_repo_name(cur, gitdir),
                    "branch": _read_head(gitdir),
                    "worktree": _norm(cur),
                }
            return {"repo": "", "branch": "", "worktree": ""}
        parent = os.path.dirname(cur)
        if parent == cur:
            return {"repo": "", "branch": "", "worktree": ""}
        cur = parent


# ── Thin git worktree subprocess helpers ──────────────────────────────────────

def _git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except FileNotFoundError as e:
        raise MailError("git is not installed or not on PATH.") from e
    except subprocess.TimeoutExpired as e:
        raise MailError("git command timed out.") from e


def _repo_root(repo_path: str | None = None) -> tuple[str, str]:
    """Return (canonical_main_root, repo_name) for a git checkout or worktree."""
    cwd = to_local_path(repo_path) if repo_path else os.getcwd()
    if not os.path.isdir(cwd):
        raise MailError(f"Directory does not exist: {cwd}")
    r = _git(["rev-parse", "--git-common-dir", "--show-toplevel"], cwd)
    if r.returncode != 0:
        raise MailError(f"Not a git repository: {cwd}")
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    common_raw, toplevel = lines[0], lines[1]
    common = common_raw if os.path.isabs(common_raw) else os.path.normpath(os.path.join(cwd, common_raw))
    main_root = os.path.realpath(os.path.dirname(common) if os.path.basename(common) == ".git" else toplevel)
    repo_name = os.path.basename(main_root.rstrip("/\\"))
    return main_root, repo_name


def list_worktrees(repo_path: str | None = None) -> list[dict[str, str | bool]]:
    """List git worktrees for the repository containing `repo_path`."""
    main_root, repo_name = _repo_root(repo_path)
    r = _git(["worktree", "list", "--porcelain"], main_root)
    if r.returncode != 0:
        raise MailError(r.stderr.strip() or "Failed to list git worktrees.")
    items: list[dict[str, str | bool]] = []
    cur: dict[str, str | bool] = {}
    for line in r.stdout.splitlines() + [""]:
        if not line.strip():
            if cur.get("worktree"):
                cur.setdefault("branch", "")
                cur.setdefault("head", "")
                cur["repo"] = repo_name
                cur["primary"] = len(items) == 0
                items.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["worktree"] = _norm(line[9:].strip())
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()[:7]
        elif line.startswith("branch "):
            ref = line[7:].strip()
            cur["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
    return items


def add_worktree(
    branch: str,
    repo_path: str | None = None,
    base: str | None = None,
    target_path: str | None = None,
) -> dict[str, str | bool]:
    """Create a sibling git worktree for `branch` (creating the branch if it does not exist)."""
    branch = (branch or "").strip()
    if not branch or branch.startswith("-"):
        raise MailError("Provide a valid branch name (not starting with '-').")
    main_root, repo_name = _repo_root(repo_path)
    chk = _git(["check-ref-format", "--branch", branch], main_root)
    if chk.returncode != 0:
        raise MailError(f"Invalid git branch name: '{branch}'.")

    # Refuse if branch is already checked out in another worktree.
    for wt in list_worktrees(main_root):
        if wt.get("branch") == branch:
            raise MailError(f"Branch '{branch}' is already checked out at {wt['worktree']}.")

    if target_path:
        dest = os.path.realpath(to_local_path(target_path))
    else:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-") or "worktree"
        parent = os.path.dirname(main_root)
        dest = os.path.join(parent, f"{repo_name}-worktrees", safe)

    if os.path.exists(dest):
        raise MailError(f"Target path already exists: {dest}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    exists = _git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], main_root).returncode == 0
    if exists:
        if base:
            raise MailError(f"Branch '{branch}' already exists; omit base to check it out.")
        cmd = ["worktree", "add", dest, branch]
    else:
        cmd = ["worktree", "add", "-b", branch, dest]
        if base:
            base = base.strip()
            if base.startswith("-"):
                raise MailError("Invalid base ref.")
            cmd.append(base)
    res = _git(cmd, main_root)
    if res.returncode != 0:
        raise MailError(res.stderr.strip() or f"Failed to create worktree for '{branch}'.")
    return {
        "repo": repo_name,
        "branch": branch,
        "worktree": _norm(dest),
        "created_branch": not exists,
    }


def remove_worktree(
    branch_or_path: str,
    repo_path: str | None = None,
    force: bool = False,
    before_remove: Callable[[dict[str, str]], None] | None = None,
) -> dict[str, str]:
    """Safely remove a non-primary git worktree (refuses if dirty unless force=True).

    `before_remove` gets {repo, branch, worktree} once the target is resolved and may raise
    MailError to veto the removal (the MCP tool uses it to check who owns the worktree)."""
    target = (branch_or_path or "").strip()
    if not target:
        raise MailError("Specify the branch name or path of the worktree to remove.")
    main_root, repo_name = _repo_root(repo_path)
    want_path = _norm(to_local_path(target)) if ("/" in target or "\\" in target or os.path.exists(target)) else ""

    match = None
    for wt in list_worktrees(main_root):
        if wt.get("branch") == target or (want_path and str(wt["worktree"]).lower() == want_path.lower()):
            match = wt
            break
    if not match:
        raise MailError(f"No worktree found matching '{target}'.")
    if match.get("primary"):
        raise MailError("Cannot remove the primary repository worktree.")

    wt_path = str(match["worktree"])
    if not force and os.path.isdir(wt_path):
        st = _git(["status", "--porcelain"], wt_path)
        if st.returncode == 0 and st.stdout.strip():
            raise MailError(
                f"Worktree '{wt_path}' has uncommitted changes. Commit/stash them first, "
                f"or let the user run: session-mail worktree remove --force {target}"
            )

    info = {"repo": repo_name, "branch": str(match.get("branch") or ""), "worktree": wt_path}
    if before_remove:
        before_remove(info)

    cmd = ["worktree", "remove"] + (["--force"] if force else []) + [wt_path]
    res = _git(cmd, main_root)
    if res.returncode != 0:
        raise MailError(res.stderr.strip() or f"Failed to remove worktree '{wt_path}'.")
    return info
