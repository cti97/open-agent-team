"""Closed feedback: what a run learned becomes issues that re-enter the queue.

The loop is only closed if the team's own output is an input. Two things are filed
back automatically, and nothing else:

* **limitations the run recorded** — a worker edited files it does not own, the test
  files were changed, the review was green without itemised findings, no checks were
  configured. Each is a real risk that a green checkmark hides.
* **review findings that did not block** — the reviewer noticed something and let the
  change through anyway. That is the backlog nobody writes down.
* **post-merge failures** — a required check failed on the merge commit, which is the
  one signal the pipeline cannot see from inside its own run.

Everything is fingerprinted and filed once. Re-running `oat feedback` never floods
the queue with the same issue twice, and a feedback issue never becomes feedback
about itself.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MARKER = "<!-- oat:feedback"
LEDGER = "filed.json"

#: notes that are worth an issue, keyed by the fragment that identifies them.
NOTE_TITLES = (
    ("edited files it does not own", "Ownership violation: a worker edited files outside its task"),
    ("test files themselves were changed", "Tests changed in the same commit: verify they still fail without the fix"),
    ("PASS without itemised findings", "Review was green without findings: tighten the reviewer checklist"),
    ("no checks configured", "No checks configured: verification rested on the review alone"),
    ("no hidden holdout checks", "No held-out checks authored: evaluation independence was not enforced"),
    ("no checks were executed", "No checks executed: a green run proved nothing"),
    ("reviewer cited", "Reviewer cited a different SHA than the candidate"),
    ("verification failed on", "Verification failed: the change was delivered only after a repair"),
)


@dataclass
class Feedback:
    key: str
    title: str
    body: str
    source: str
    labels: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "body": self.body,
            "source": self.source,
            "labels": self.labels,
        }


# --------------------------------------------------------------------------- #
# Collecting signals
# --------------------------------------------------------------------------- #


def fingerprint(*parts: str) -> str:
    digest = hashlib.sha1("|".join(part.strip().lower() for part in parts).encode("utf-8"))
    return digest.hexdigest()[:12]


def from_notes(issue: int, notes: list[str]) -> list[Feedback]:
    """One issue per limitation the run recorded, capped and de-duplicated."""
    collected: list[Feedback] = []
    seen: set[str] = set()
    for note in notes:
        text = note.strip()
        if not text:
            continue
        key = fingerprint(str(issue), "note", text)
        if key in seen:
            continue
        seen.add(key)
        title = next((t for fragment, t in NOTE_TITLES if fragment in text), text[:80])
        body = (
            f"Filed automatically from the run on issue #{issue}.\n\n"
            f"**What the run recorded**\n\n> {text}\n\n"
            f"**Why this is an issue**\n\n"
            f"A green run is evidence only for what was actually checked. This note says a part of "
            f"that evidence is weaker than it looks, so the gap should be closed deliberately — "
            f"either by fixing the cause or by recording the decision to accept it.\n\n"
            f"{MARKER} issue={issue} key={key} -->\n"
        )
        collected.append(Feedback(key=key, title=title, body=body, source="note",
                                  labels=["ai-team", "ai-team/feedback"]))
    return collected


def from_findings(issue: int, findings: list[dict[str, Any]]) -> list[Feedback]:
    """Non-blocking review findings: the reviewer noticed, and let it through."""
    collected: list[Feedback] = []
    for finding in findings or []:
        if not isinstance(finding, dict):
            continue
        message = str(finding.get("message") or finding.get("issue") or "").strip()
        if not message:
            continue
        severity = str(finding.get("severity") or "minor").lower()
        where = str(finding.get("file") or finding.get("path") or "")
        line = finding.get("line")
        if where and line:
            where = f"{where}:{line}"
        key = fingerprint(str(issue), "finding", message, where)
        body = (
            f"Raised by the code review on issue #{issue} and delivered anyway.\n\n"
            f"**Finding** ({severity})\n\n> {message}\n\n"
            f"**Location**\n\n{'`' + where + '`' if where else '_(not specified)_'}\n\n"
            f"{MARKER} issue={issue} key={key} -->\n"
        )
        collected.append(Feedback(key=key, title=message[:100], body=body, source="review",
                                  labels=["ai-team", "ai-team/feedback"]))
    return collected


def from_post_merge(issue: int, checks: list[dict[str, Any]], *, pr: str = "") -> list[Feedback]:
    """Required checks that failed after the merge — the signal from outside the run."""
    collected: list[Feedback] = []
    for check in checks or []:
        conclusion = str(check.get("conclusion") or check.get("state") or "").upper()
        if conclusion not in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED"):
            continue
        name = str(check.get("name") or check.get("context") or "unnamed check")
        url = str(check.get("detailsUrl") or check.get("targetUrl") or "")
        key = fingerprint(str(issue), "post-merge", name)
        body = (
            f"`{name}` failed after issue #{issue} was merged"
            + (f" in {pr}" if pr else "")
            + ".\n\n"
            f"**Check**\n\n- name: `{name}`\n- result: {conclusion}\n"
            + (f"- details: {url}\n" if url else "")
            + "\n**Why this is an issue**\n\n"
            "The pipeline verified a SHA before merge; this failure happened on the branch that "
            "the merge produced. Either the merge combined changes in a way nobody tested, or the "
            "check is flaky. Both are worth a decision, neither is worth guessing.\n\n"
            f"{MARKER} issue={issue} key={key} -->\n"
        )
        collected.append(Feedback(key=key, title=f"Post-merge check failed: {name}", body=body,
                                  source="post-merge", labels=["ai-team", "ai-team/feedback"]))
    return collected


def read_pr_checks(cfg, pr: str, gh: str = "gh") -> tuple[list[dict[str, Any]], str]:
    """Ask GitHub for the merge state and its checks. Empty on any failure."""
    try:
        proc = subprocess.run(
            [gh, "pr", "view", str(pr), "--json", "state,mergedAt,statusCheckRollup"],
            cwd=str(cfg.root), capture_output=True, text=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return [], "gh is not available"
    if proc.returncode != 0:
        return [], proc.stderr.strip()[:200] or "gh pr view failed"
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return [], "gh returned something that is not JSON"
    if not payload.get("mergedAt"):
        return [], f"PR {pr} is not merged yet"
    rollup = payload.get("statusCheckRollup") or []
    checks = []
    for entry in rollup:
        if not isinstance(entry, dict):
            continue
        checks.append({
            "name": entry.get("name") or entry.get("context"),
            "conclusion": entry.get("conclusion") or entry.get("state"),
            "detailsUrl": entry.get("detailsUrl") or entry.get("targetUrl") or "",
        })
    return checks, ""


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #


def ledger_path(cfg, issue: int) -> Path:
    return cfg.root / cfg.project.state_dir / f"issue-{issue}" / LEDGER


def read_ledger(cfg, issue: int) -> dict[str, str]:
    path = ledger_path(cfg, issue)
    if not path.exists():
        return {}
    try:
        return dict(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError):
        return {}


def _write_ledger(cfg, issue: int, ledger: dict[str, str]) -> None:
    path = ledger_path(cfg, issue)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, indent=2, sort_keys=True), encoding="utf-8")


def next_issue_number(cfg) -> int:
    """Continue the numbering of the request files already on disk."""
    highest = 0
    for path in (cfg.root / "docs" / "work-items").glob("issue-*.md"):
        match = re.match(r"issue-(\d+)", path.name)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest + 1


def file_feedback(cfg, origin_issue: int, feedback: Feedback, *, gh: str = "gh") -> tuple[bool, str]:
    """File one feedback issue. Returns (filed, destination or reason)."""
    ledger = read_ledger(cfg, origin_issue)
    if feedback.key in ledger:
        return False, f"already filed as {ledger[feedback.key]}"

    if cfg.project.issue_source == "gh":
        try:
            proc = subprocess.run(
                [gh, "issue", "create", "--title", feedback.title, "--body", feedback.body,
                 *sum((["--label", label] for label in feedback.labels), [])],
                cwd=str(cfg.root), capture_output=True, text=True, timeout=120,
            )
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            return False, f"gh is unusable: {exc}"
        if proc.returncode != 0:
            return False, proc.stderr.strip()[:200] or "gh issue create failed"
        destination = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout else "created"
    else:
        number = next_issue_number(cfg)
        path = cfg.root / "docs" / "work-items" / f"issue-{number}.request.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"# {feedback.title}\n\n{feedback.body}",
            encoding="utf-8",
        )
        destination = str(path.relative_to(cfg.root))

    ledger[feedback.key] = destination
    _write_ledger(cfg, origin_issue, ledger)
    return True, destination


def collect(cfg, issue: int, *, pr: str = "", gh: str = "gh") -> tuple[list[Feedback], list[str]]:
    """Everything worth filing for one finished issue, plus why nothing was."""
    problems: list[str] = []
    report = _load_report(cfg, issue)
    if report is None:
        if not pr:
            problems.append(f"issue #{issue} has no report yet; nothing to file")
        notes: list[str] = []
        findings: list[dict[str, Any]] = []
    else:
        notes = list(report.get("notes") or [])
        findings = [f for f in (report.get("findings") or []) if isinstance(f, dict)]

    feedback = from_notes(issue, notes) + from_findings(issue, findings)

    if pr:
        checks, why_not = read_pr_checks(cfg, pr, gh)
        if why_not and why_not != f"PR {pr} is not merged yet":
            problems.append(why_not)
        feedback += from_post_merge(issue, checks, pr=f"PR #{pr}")

    ledger = read_ledger(cfg, issue)
    fresh = [item for item in feedback if item.key not in ledger]
    if feedback and not fresh:
        problems.append(f"all {len(feedback)} signal(s) were already filed")
    limit = max(1, int(cfg.queue.max_feedback_per_run))
    if len(fresh) > limit:
        problems.append(
            f"{len(fresh)} signals found, filing {limit} (raise queue.max_feedback_per_run to file more)"
        )
        fresh = fresh[:limit]
    return fresh, problems


def _load_report(cfg, issue: int) -> dict[str, Any] | None:
    path = cfg.root / cfg.project.state_dir / f"issue-{issue}" / "report.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    return None


def write_report(cfg, report) -> Path:
    """Persist the run report as JSON so feedback does not depend on a transcript."""
    path = cfg.root / cfg.project.state_dir / f"issue-{report.issue}" / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    return path


def render(items: list[Feedback], problems: list[str]) -> str:
    if not items and not problems:
        return "Nothing to file: this run recorded no limitations and the review raised no findings."
    lines = []
    for item in items:
        lines.append(f"- [{item.source}] {item.title}")
    for problem in problems:
        lines.append(f"  note: {problem}")
    return "\n".join(lines)
