"""Handoffs: the evidence a worker returns, collected from git rather than trust.

A worker's prose is a claim. The commit list, the changed files and the exit
codes recorded here are what the integrator and reviewer actually use.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent import AgentResult
from .contract import Task
from .gitutils import changed_files, commits_since, head_sha, is_clean, short


@dataclass
class Handoff:
    role: str
    task_id: str
    branch: str
    worktree: str
    start_sha: str
    head_sha: str
    commits: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    summary: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    dirty: bool = False
    tool_errors: int = 0

    @property
    def ok(self) -> bool:
        return not self.blockers and bool(self.commits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "task": self.task_id,
            "branch": self.branch,
            "worktree": self.worktree,
            "starting_sha": self.start_sha,
            "commit_shas": self.commits,
            "changed_files": self.changed_files,
            "summary": self.summary,
            "checks": self.checks,
            "blockers": self.blockers,
            "uncommitted_changes": self.dirty,
            "tool_errors": self.tool_errors,
        }

    def to_markdown(self) -> str:
        checks = "\n".join(
            f"  - `{item.get('command', '?')}` → exit {item.get('exit_code', '?')}" for item in self.checks
        ) or "  - (none reported)"
        return (
            f"**{self.task_id} · {self.role}**\n"
            f"- branch: `{self.branch}`\n"
            f"- starting SHA: `{short(self.start_sha)}` → head `{short(self.head_sha)}`\n"
            f"- commits: {', '.join(short(c) for c in self.commits) or '(none)'}\n"
            f"- changed files: {', '.join(self.changed_files) or '(none)'}\n"
            f"- checks:\n{checks}\n"
            f"- blockers: {', '.join(self.blockers) or 'none'}\n"
            f"- summary: {self.summary.strip()[:600] or '(none)'}\n"
        )


def collect(worktree: Path, task: Task, branch: str, start_sha: str, result: AgentResult) -> Handoff:
    head = head_sha(worktree)
    commits = commits_since(worktree, start_sha) if head != start_sha else []
    payload = result.payload or {}
    raw_checks = payload.get("checks") or []
    checks = [c for c in raw_checks if isinstance(c, dict)] if isinstance(raw_checks, list) else []
    blockers = [str(b) for b in (payload.get("blockers") or [])] if isinstance(payload.get("blockers"), list) else []
    if result.error:
        blockers.append(result.error)
    return Handoff(
        role=result.role,
        task_id=task.id,
        branch=branch,
        worktree=str(worktree),
        start_sha=start_sha,
        head_sha=head,
        commits=commits,
        changed_files=changed_files(worktree, start_sha),
        summary=result.summary or str(payload.get("summary", "")),
        checks=checks,
        blockers=blockers,
        dirty=not is_clean(worktree),
        tool_errors=sum(1 for entry in result.tool_log if entry.get("is_error")),
    )


def ownership_violations(handoff: Handoff, owned: list[str]) -> list[str]:
    from .contract import _matches

    violations = []
    for path in handoff.changed_files:
        if not any(_matches(path, pattern) for pattern in owned):
            violations.append(path)
    return violations


def save(handoffs: list[Handoff], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([h.to_dict() for h in handoffs], indent=2), encoding="utf-8")
