"""One git worktree per worker: isolation without copying the repository.

Every worker starts from the same recorded commit on its own branch, so six
models can edit in parallel without overwriting each other, and the integrator
can see exactly what each one produced.
"""

from __future__ import annotations

import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from . import log
from .gitutils import branch_exists, ensure_ignored, git, head_sha, try_git


@dataclass
class Worktree:
    role: str
    task_id: str
    path: Path
    branch: str
    start_sha: str

    def exists(self) -> bool:
        return self.path.exists() and (self.path / ".git").exists()


class WorktreeManager:
    def __init__(self, repo: Path, base_dir: Path, prefix: str = "ai-team", issue: int = 0) -> None:
        self.repo = repo
        self.base_dir = base_dir
        self.prefix = prefix
        self.issue = issue
        # `git worktree add` scans every entry under .git/worktrees, including
        # ones another process is still creating. Two concurrent adds can see
        # a half-written commondir and fail, so serialise metadata mutations.
        self._lock = threading.RLock()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    # -- naming ----------------------------------------------------------- #
    def branch_for(self, role: str, task_id: str) -> str:
        suffix = f"{self.issue}/{role}" + (f"/{task_id}" if task_id else "")
        return f"{self.prefix}/{suffix}"

    def path_for(self, role: str, task_id: str) -> Path:
        name = f"{role}-{task_id}" if task_id else role
        return self.base_dir / f"issue-{self.issue}" / name

    # -- lifecycle -------------------------------------------------------- #
    def create(self, role: str, task_id: str, start_sha: str) -> Worktree:
        with self._lock:
            branch = self.branch_for(role, task_id)
            path = self.path_for(role, task_id)
            if path.exists() and (path / ".git").exists():
                log.info(f"reusing worktree {path.name}", role)
                return Worktree(role, task_id, path, branch, start_sha)
            if path.exists():
                shutil.rmtree(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            ensure_ignored(self.repo, self._rel_ignored(path))
            if branch_exists(self.repo, branch):
                git(self.repo, "worktree", "add", str(path), branch)
            else:
                git(self.repo, "worktree", "add", "-b", branch, str(path), start_sha)
            log.info(f"worktree {self._display(path)} on {branch} @ {start_sha[:7]}", role)
            return Worktree(role, task_id, path, branch, start_sha)

    def _display(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.repo))
        except ValueError:
            return str(path)

    def _rel_ignored(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.repo)
            return f"{rel.parts[0]}/"
        except ValueError:  # worktrees outside the repo are not gitignored
            return ""

    def create_named(self, name: str, branch: str, start_sha: str) -> Worktree:
        """Create (or reuse) a worktree with an explicit name and branch."""
        with self._lock:
            path = self.base_dir / f"issue-{self.issue}" / name
            if path.exists() and (path / ".git").exists():
                return Worktree(name, "", path, branch, start_sha)
            if path.exists():
                shutil.rmtree(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            ensure_ignored(self.repo, self._rel_ignored(path))
            if branch_exists(self.repo, branch):
                git(self.repo, "worktree", "add", str(path), branch)
            else:
                git(self.repo, "worktree", "add", "-b", branch, str(path), start_sha)
            log.info(f"worktree {self._display(path)} on {branch} @ {start_sha[:7]}")
            return Worktree(name, "", path, branch, start_sha)

    def create_detached(self, name: str, sha: str) -> Worktree:
        """A read-only-ish checkout at an exact commit (used for verification)."""
        with self._lock:
            path = self.base_dir / f"issue-{self.issue}" / name
            if path.exists() and (path / ".git").exists():
                git(path, "checkout", "--detach", sha, check=False)
                return Worktree(name, "", path, "(detached)", sha)
            if path.exists():
                shutil.rmtree(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            ensure_ignored(self.repo, self._rel_ignored(path))
            git(self.repo, "worktree", "add", "--detach", str(path), sha)
            return Worktree(name, "", path, "(detached)", sha)

    def remove(self, wt: Worktree) -> None:
        with self._lock:
            code, _, _ = try_git(self.repo, "worktree", "remove", "--force", str(wt.path))
            if code != 0 and wt.path.exists():
                shutil.rmtree(wt.path, ignore_errors=True)
            try_git(self.repo, "worktree", "prune")

    def remove_all(self, issue: int | None = None) -> int:
        """Remove every agent worktree (optionally only those for one issue)."""
        with self._lock:
            root = (self.base_dir / f"issue-{issue}" if issue else self.base_dir).resolve()
            removed = 0
            code, out, _ = try_git(self.repo, "worktree", "list", "--porcelain")
            if code != 0:
                return removed
            for block in out.split("\n\n"):
                line = next((row for row in block.splitlines() if row.startswith("worktree ")), "")
                if not line:
                    continue
                path = Path(line[len("worktree ") :]).resolve()
                if root == path or root in path.parents:
                    self.remove(Worktree("", "", path, "", ""))
                    removed += 1
            return removed

    def head(self, wt: Worktree) -> str:
        return head_sha(wt.path)
