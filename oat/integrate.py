"""Integration: replay worker commits onto the integration branch in dependency order.

Conflicts are never resolved by guessing. A conflicted cherry-pick is aborted,
the affected files are reported, and the run stops for reassignment.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import log
from .gitutils import changed_files, head_sha, is_clean, short, try_git
from .handoff import Handoff


@dataclass
class IntegrationResult:
    start_sha: str
    sha: str
    applied: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    conflict_files: list[str] = field(default_factory=list)
    clean: bool = True

    def to_dict(self) -> dict:
        return {
            "start_sha": self.start_sha,
            "resulting_sha": self.sha,
            "applied": self.applied,
            "conflicts": self.conflicts,
            "conflict_files": self.conflict_files,
            "clean": self.clean,
        }


def integrate(repo: Path, handoffs: list[Handoff], order: list[str]) -> IntegrationResult:
    """Cherry-pick every commit from every handoff, honouring the task order.

    `order` is a list of task ids, dependencies first. Commits inside a handoff
    keep their own order, which is the order the worker made them in.
    """
    start = head_sha(repo)
    result = IntegrationResult(start_sha=start, sha=start)

    if not is_clean(repo):
        result.clean = False
        result.conflicts.append("integration checkout was dirty before integration")
        return result

    by_task = {h.task_id: h for h in handoffs}
    ordered = [by_task[tid] for tid in order if tid in by_task]
    ordered += [h for h in handoffs if h.task_id not in order]

    for handoff in ordered:
        if not handoff.commits:
            log.warn(f"nothing to integrate from {handoff.task_id}", handoff.role)
            result.conflicts.append(f"{handoff.task_id} produced no commits")
            result.clean = False
            continue
        for sha in handoff.commits:
            code, out, err = try_git(repo, "cherry-pick", "-x", sha)
            if code == 0:
                result.applied.append(sha)
                log.info(f"integrated {short(sha)} from {handoff.task_id}", handoff.role)
                continue
            files = _conflict_files(repo)
            try_git(repo, "cherry-pick", "--abort")
            result.clean = False
            result.conflicts.append(
                f"{handoff.task_id}: commit {short(sha)} did not apply cleanly ({err.splitlines()[0] if err else 'conflict'})"
            )
            result.conflict_files = sorted(set(result.conflict_files) | set(files))
            log.error(f"conflict on {short(sha)}: {', '.join(files) or 'unknown files'}", handoff.role)
            result.sha = head_sha(repo)
            return result

    result.sha = head_sha(repo)
    return result


def _conflict_files(repo: Path) -> list[str]:
    code, out, _ = try_git(repo, "diff", "--name-only", "--diff-filter=U")
    return out.splitlines() if code == 0 and out else []


def verify_integration(repo: Path, expected_base: str, result: IntegrationResult) -> list[str]:
    """Sanity checks after integration, before verification starts."""
    problems = []
    if not is_clean(repo):
        problems.append("integration checkout has uncommitted changes after integration")
    if result.sha == expected_base and not result.applied:
        problems.append("no worker commits were integrated")
    if result.conflicts:
        problems.extend(result.conflicts)
    return problems


def integrated_files(repo: Path, base: str) -> list[str]:
    return changed_files(repo, base)
