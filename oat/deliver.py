"""Delivery: one draft PR that carries its own evidence.

A reviewer should be able to see what changed, why, and what proves it without
reading six transcripts. The PR is always created as a draft; merging is a
human decision.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import log
from .contract import Contract
from .gitutils import head_sha, is_clean, short, try_git
from .handoff import Handoff
from .verify import CheckResult, Verdict, render_checks


@dataclass
class DeliveryResult:
    body_path: Path
    url: str = ""
    number: int | None = None
    is_draft: bool = False
    head_sha: str = ""
    pushed: bool = False
    skipped: bool = False
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "body_path": str(self.body_path),
            "url": self.url,
            "number": self.number,
            "is_draft": self.is_draft,
            "head_sha": self.head_sha,
            "pushed": self.pushed,
            "skipped": self.skipped,
            "errors": self.errors,
        }


def preflight(repo: Path, candidate: str, checks: list[CheckResult], verdict: Verdict,
              checks_passed: bool) -> list[str]:
    problems = []
    if not is_clean(repo):
        problems.append("working tree is not clean; commit or discard changes first")
    head = head_sha(repo)
    if head != candidate:
        problems.append(f"HEAD {short(head)} does not match the verified SHA {short(candidate)}")
    if not checks_passed:
        problems.append("required checks did not pass")
    if not verdict.passed:
        problems.append(f"review verdict was {verdict.verdict}")
    return problems


def build_pr_body(
    contract: Contract,
    *,
    candidate: str,
    base: str,
    branch: str,
    checks: list[CheckResult],
    verdict: Verdict,
    handoffs: list[Handoff],
    integrated_files: list[str],
    repair_cycles: int,
    limitations: list[str] | None = None,
    holdouts: list[dict[str, Any]] | None = None,
) -> str:
    criteria = "\n".join(f"- [x] {item}" for item in contract.acceptance_criteria) or "- (none)"
    files = "\n".join(f"- `{path}`" for path in integrated_files) or "- (none)"
    holdout_lines = []
    for item in holdouts or []:
        result = "pass" if item.get("passed") else f"fail (exit {item.get('exit_code', '?')})"
        holdout_lines.append(f"| {item.get('name', item.get('id', '?'))} | {result} |")
    hidden = (
        "Held-out checks authored with the contract, before any code existed, and never shown to "
        "the engineers (commands withheld by design):\n\n"
        "| check | result |\n|---|---|\n" + "\n".join(holdout_lines)
        if holdout_lines
        else "No held-out checks were authored for this contract; the criteria rest on the review."
    )
    worker_lines = []
    for handoff in handoffs:
        worker_lines.append(
            f"| {handoff.task_id} | {handoff.role} | `{handoff.branch}` | "
            f"{', '.join(short(c) for c in handoff.commits) or '—'} | {len(handoff.changed_files)} |"
        )
    workers = (
        "| Task | Role | Branch | Commits | Files |\n|---|---|---|---|---|\n" + "\n".join(worker_lines)
        if worker_lines else "_(no worker handoffs recorded)_"
    )
    limits = "\n".join(f"- {item}" for item in (limitations or [])) or "- None recorded by the team."
    return f"""\
## What this fixes

Closes #{contract.issue} — {contract.title}

{contract.summary.strip()}

## Acceptance criteria

{criteria}

## Changes

{files}

## Team and provenance

{workers}

Integrated into `{branch}` from base `{base}` after {repair_cycles} repair cycle(s).
Approval is bound to commit `{candidate}`.

## Verification evidence

Deterministic checks on `{short(candidate)}`:

{render_checks(checks)}

Independent review: **{verdict.verdict}**{f' — {verdict.summary.strip()[:400]}' if verdict.summary else ""}

{hidden}

## Reviewed commit

```
{candidate}
```

## Known limitations

{limits}

## How to review

1. Check the acceptance criteria against the diff.
2. Re-run the checks above locally.
3. Confirm the commit SHA still matches; any new commit needs a new verification cycle.

_Opened as a draft by open-agent-team. A human decides when this is ready to merge._
"""


def gh_available(gh: str = "gh") -> bool:
    return shutil.which(gh) is not None


def run_gh(args: list[str], cwd: Path, gh: str = "gh") -> tuple[int, str, str]:
    try:
        proc = subprocess.run([gh, *args], cwd=str(cwd), capture_output=True, text=True, timeout=300)
    except (FileNotFoundError, PermissionError) as exc:
        return 127, "", f"gh is not executable from here: {exc}"
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def push_branch(repo: Path, branch: str, dry_run: bool = False) -> tuple[bool, str]:
    if dry_run:
        return True, "(dry run: push skipped)"
    code, out, err = try_git(repo, "push", "--set-upstream", "origin", branch, timeout=600)
    if code != 0:
        return False, err or out
    return True, out or "pushed"


def existing_pr(repo: Path, branch: str, gh: str = "gh") -> dict[str, Any] | None:
    code, out, err = run_gh(
        ["pr", "list", "--head", branch, "--state", "all", "--json", "number,url,isDraft,title"], repo, gh
    )
    if code != 0:
        log.warn(f"gh pr list failed: {err[:200]}")
        return None
    try:
        items = json.loads(out or "[]")
    except json.JSONDecodeError:
        return None
    return items[0] if items else None


def create_or_update_pr(
    repo: Path,
    *,
    branch: str,
    base: str,
    title: str,
    body_path: Path,
    gh: str = "gh",
    dry_run: bool = False,
) -> DeliveryResult:
    result = DeliveryResult(body_path=body_path)
    if dry_run:
        result.skipped = True
        log.info(f"dry run: PR body written to {body_path}")
        return result
    if not gh_available(gh):
        result.skipped = True
        result.errors.append("gh CLI not found; PR body written but no draft PR was opened")
        return result

    existing = existing_pr(repo, branch, gh)
    if existing:
        code, out, err = run_gh(
            ["pr", "edit", str(existing["number"]), "--title", title, "--body-file", str(body_path)],
            repo, gh,
        )
        result.number = existing.get("number")
        result.url = existing.get("url", "")
        if code != 0:
            result.errors.append(f"gh pr edit failed: {err[:300]}")
    else:
        base_head = try_git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD")
        if base_head[0] != 0:
            log.warn("origin/HEAD is not set; using the configured base branch")
        code, out, err = run_gh(
            ["pr", "create", "--draft", "--base", base, "--head", branch, "--title", title,
             "--body-file", str(body_path)],
            repo, gh,
        )
        if code != 0:
            result.errors.append(f"gh pr create failed: {err[:300]}")
            return result
        result.url = out.splitlines()[-1].strip() if out else ""
        try:
            result.number = int(result.url.rstrip("/").split("/")[-1])
        except ValueError:
            result.number = None

    # Verify what GitHub actually received, not what we asked for.
    code, out, err = run_gh(
        ["pr", "view", branch, "--json", "url,isDraft,baseRefName,headRefName,headRefOid"], repo, gh
    )
    if code != 0:
        result.errors.append(f"could not verify the pull request: {err[:300]}")
        return result
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        result.errors.append("could not parse `gh pr view` output")
        return result
    result.url = data.get("url", result.url)
    result.is_draft = bool(data.get("isDraft"))
    result.head_sha = data.get("headRefOid", "")
    if not result.is_draft:
        result.errors.append("pull request is not a draft")
    if data.get("baseRefName") and data["baseRefName"] != base:
        result.errors.append(f"PR base is {data['baseRefName']}, expected {base}")
    return result
