"""Thin, explicit git helpers. No third-party git library, no hidden state."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT_ENV = {
    "GIT_AUTHOR_NAME": "open-agent-team",
    "GIT_AUTHOR_EMAIL": "agent@localhost",
    "GIT_COMMITTER_NAME": "open-agent-team",
    "GIT_COMMITTER_EMAIL": "agent@localhost",
    "GIT_TERMINAL_PROMPT": "0",
}


class GitError(RuntimeError):
    pass


def git(cwd: str | Path, *args: str, check: bool = True, timeout: int = 300) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **GIT_ENV},
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def try_git(cwd: str | Path, *args: str, timeout: int = 300) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, **GIT_ENV},
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def rev_parse(cwd: str | Path, ref: str = "HEAD") -> str:
    return git(cwd, "rev-parse", ref)


def head_sha(cwd: str | Path) -> str:
    return rev_parse(cwd, "HEAD")


def is_clean(cwd: str | Path) -> bool:
    return git(cwd, "status", "--porcelain") == ""


def current_branch(cwd: str | Path) -> str:
    code, out, _ = try_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD")
    return out if code == 0 else ""


def branch_exists(repo: str | Path, branch: str) -> bool:
    code, _, _ = try_git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    return code == 0


def remote_branch_exists(repo: str | Path, branch: str) -> bool:
    code, _, _ = try_git(repo, "ls-remote", "--exit-code", "--heads", "origin", branch)
    return code == 0


def commit_all(workdir: str | Path, message: str) -> str | None:
    """Stage everything and commit. Returns the new SHA, or None when there was nothing to commit."""
    if is_clean(workdir):
        return None
    git(workdir, "add", "-A")
    git(workdir, "commit", "-m", message, "--no-verify")
    return head_sha(workdir)


def changed_files(workdir: str | Path, base: str) -> list[str]:
    code, out, _ = try_git(workdir, "diff", "--name-only", base, "HEAD")
    if code != 0:
        return []
    return [line for line in out.splitlines() if line.strip()]


def commits_since(workdir: str | Path, base: str) -> list[str]:
    code, out, _ = try_git(workdir, "rev-list", "--reverse", f"{base}..HEAD")
    if code != 0 or not out:
        return []
    return out.splitlines()


def ensure_ignored(repo: str | Path, pattern: str) -> bool:
    """Add a path to .gitignore when missing. Returns True when the file changed."""
    path = Path(repo) / ".gitignore"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = {line.strip() for line in existing.splitlines()}
    if pattern in lines or pattern.rstrip("/") in lines:
        return False
    addition = ("" if existing.endswith("\n") or not existing else "\n") + f"{pattern}\n"
    path.write_text(existing + addition, encoding="utf-8")
    return True


def short(sha: str) -> str:
    return sha[:7] if sha else "(none)"
