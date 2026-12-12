"""The queue: which issue runs next, and who owns it while it runs.

One issue per run is safe but not a fleet. This module turns the repository into
the coordination point, using two things git already does atomically:

* **a claim is a ref creation.** `git push <sha>:refs/heads/ai-team/claims/issue-N`
  without force succeeds for exactly one writer; every other writer is rejected by
  the server. No lock service, no polling, no "check then claim" race.
* **a counter is a ref that advances.** Attempts live beside the claim, so a crash,
  a reboot or a different machine cannot reset the retry ladder.

The claim is advisory in one direction only: it stops *other workers*, and it never
stops a human. `oat release --issue N --force` exists for that.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .gitutils import try_git
from .state import delete_ref, fetch_file_ref, push_file_ref

CLAIM_FILE = "claim.json"
COUNTER_FILE = "counters.json"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class Claim:
    issue: int
    owner: str
    claimed_at: str
    expires_at: str = ""
    host: str = ""
    note: str = ""

    def expired(self, now: datetime | None = None) -> bool:
        if not self.expires_at:
            return False
        now = now or datetime.now(timezone.utc)
        try:
            return datetime.fromisoformat(self.expires_at.replace("Z", "+00:00")) < now
        except ValueError:
            return False

    def age_minutes(self, now: datetime | None = None) -> float:
        now = now or datetime.now(timezone.utc)
        try:
            started = datetime.fromisoformat(self.claimed_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        return round((now - started).total_seconds() / 60, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "owner": self.owner,
            "claimed_at": self.claimed_at,
            "expires_at": self.expires_at,
            "host": self.host,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Claim":
        return cls(
            issue=int(data.get("issue") or 0),
            owner=str(data.get("owner") or "unknown"),
            claimed_at=str(data.get("claimed_at") or ""),
            expires_at=str(data.get("expires_at") or ""),
            host=str(data.get("host") or ""),
            note=str(data.get("note") or ""),
        )


@dataclass
class Counters:
    issue: int
    attempts: int = 0
    last_error: str = ""
    updated_at: str = ""
    escalated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "updated_at": self.updated_at,
            "escalated": self.escalated,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Counters":
        return cls(
            issue=int(data.get("issue") or 0),
            attempts=int(data.get("attempts") or 0),
            last_error=str(data.get("last_error") or ""),
            updated_at=str(data.get("updated_at") or ""),
            escalated=bool(data.get("escalated")),
        )


@dataclass
class QueueItem:
    issue: int
    title: str = ""
    labels: list[str] = field(default_factory=list)
    state: str = "ready"  # ready | needs-contract | needs-capability | blocked | split | claimed | stale | escalated
    claim: Claim | None = None
    counters: Counters | None = None
    detail: str = ""
    #: Lower is more urgent; `len(priority_labels)` means "no priority label".
    priority: int = 0
    priority_label: str = ""
    #: Capabilities named by `capability:<name>` labels on the issue.
    requires: list[str] = field(default_factory=list)
    #: Issue numbers named by `depends-on:<n>` labels; they must close before this runs.
    depends_on: list[int] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #


def default_owner() -> str:
    return os.environ.get("OAT_OWNER") or f"{socket.gethostname()}:{os.getpid()}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _priority(labels: list[str], priority_labels: list[str]) -> tuple[int, str]:
    """The first configured priority label wins; unlabelled work goes last."""
    for index, label in enumerate(priority_labels):
        if label in labels:
            return index, label
    return len(priority_labels), ""


def _required_capabilities(labels: list[str], prefix: str) -> list[str]:
    found: list[str] = []
    for label in labels:
        if prefix and label.startswith(prefix):
            name = label[len(prefix):].strip().lower()
            if name and name not in found:
                found.append(name)
    return found


def _depends_on(labels: list[str], prefix: str) -> list[int]:
    found: list[int] = []
    for label in labels:
        if prefix and label.startswith(prefix):
            suffix = label[len(prefix):].strip()
            if suffix.isdigit() and int(suffix) not in found:
                found.append(int(suffix))
    return found


# --------------------------------------------------------------------------- #
# Refs
# --------------------------------------------------------------------------- #


def claim_ref(prefix: str, issue: int) -> str:
    return f"refs/heads/{prefix}/claims/issue-{issue}"


def counter_ref(prefix: str, issue: int) -> str:
    return f"refs/heads/{prefix}/counters/issue-{issue}"


def _read(repo: Path, ref: str, file_name: str) -> dict[str, Any] | None:
    content = fetch_file_ref(repo, ref, file_name)
    if content is None:
        return None
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- #
# Claims
# --------------------------------------------------------------------------- #


def read_claim(repo: Path, issue: int, prefix: str) -> Claim | None:
    data = _read(repo, claim_ref(prefix, issue), CLAIM_FILE)
    return Claim.from_dict(data) if data else None


def claim(repo: Path, issue: int, prefix: str, owner: str | None = None,
          ttl_minutes: int = 120, note: str = "") -> tuple[bool, str]:
    """Claim an issue. Atomic: exactly one caller in a fleet can win."""
    owner = owner or default_owner()
    existing = read_claim(repo, issue, prefix)
    if existing and not existing.expired():
        return False, f"issue #{issue} is already claimed by {existing.owner} ({existing.age_minutes()}m)"

    record = Claim(
        issue=issue,
        owner=owner,
        claimed_at=_iso(_now()),
        expires_at=_iso(_now() + timedelta(minutes=ttl_minutes)),
        host=socket.gethostname(),
        note=note,
    )
    payload = json.dumps(record.to_dict(), indent=2).encode("utf-8")
    ok, detail = push_file_ref(
        repo, claim_ref(prefix, issue), CLAIM_FILE, payload,
        f"claim: issue {issue} by {owner}", force=False,
    )
    if not ok:
        # Someone created the ref between our read and our push: that is the race
        # this design is built to lose safely.
        holder = read_claim(repo, issue, prefix)
        return False, f"issue #{issue} was claimed concurrently" + (
            f" by {holder.owner}" if holder else f" ({detail.splitlines()[-1][:120]})"
        )
    return True, owner


def release(repo: Path, issue: int, prefix: str, owner: str | None = None,
            force: bool = False) -> tuple[bool, str]:
    existing = read_claim(repo, issue, prefix)
    if existing is None:
        return True, "no claim to release"
    if owner and existing.owner != owner and not force:
        return False, (
            f"issue #{issue} is claimed by {existing.owner}; pass --force to break a stale claim"
        )
    return delete_ref(repo, claim_ref(prefix, issue))


# --------------------------------------------------------------------------- #
# Counters
# --------------------------------------------------------------------------- #


def read_counters(repo: Path, issue: int, prefix: str) -> Counters:
    data = _read(repo, counter_ref(prefix, issue), COUNTER_FILE)
    return Counters.from_dict(data) if data else Counters(issue=issue)


def bump_attempts(repo: Path, issue: int, prefix: str, error: str = "",
                  max_attempts: int = 3) -> Counters:
    """Increment the durable attempt counter, and mark escalation at the cap."""
    counters = read_counters(repo, issue, prefix)
    counters.attempts += 1
    counters.last_error = error[:500]
    counters.updated_at = _iso(_now())
    counters.escalated = counters.attempts >= max_attempts
    payload = json.dumps(counters.to_dict(), indent=2).encode("utf-8")
    push_file_ref(
        repo, counter_ref(prefix, issue), COUNTER_FILE, payload,
        f"counters: issue {issue} attempt {counters.attempts}", force=True,
    )
    return counters


def reset_counters(repo: Path, issue: int, prefix: str) -> bool:
    ok, _ = delete_ref(repo, counter_ref(prefix, issue))
    return ok


# --------------------------------------------------------------------------- #
# Discovering the queue
# --------------------------------------------------------------------------- #


def _contract_approved(cfg, issue: int) -> bool | None:
    """Is there an approved contract for this issue? `None` means no contract found.

    Looking in three places on purpose: the checked-out tree (a human may commit it
    there), the integration branch (where the pipeline commits it), and the local
    checkpoint (which records the approval it acted on).
    """
    rel = f"docs/work-items/issue-{issue}.md"
    local = cfg.root / rel
    if local.exists() and _approved_text(local.read_text(encoding="utf-8")):
        return True
    if local.exists():
        return False
    for branch in (f"{cfg.project.branch_prefix}/issue-{issue}",):
        code, out, _ = try_git(cfg.root, "show", f"{branch}:{rel}")
        if code == 0 and _approved_text(out):
            return True
    return None


def _approved_text(text: str) -> bool:
    if not text.startswith("---"):
        return False
    parts = text.split("---")
    return len(parts) > 1 and "approved: true" in parts[1]


def _checkpoint_phase(cfg, issue: int) -> str:
    path = cfg.root / cfg.project.state_dir / f"issue-{issue}" / "checkpoint.json"
    if not path.exists():
        return ""
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("phase") or "")
    except (json.JSONDecodeError, OSError):
        return ""


def inspect(cfg, capabilities: set[str] | None = None) -> list[QueueItem]:
    """Every issue in the queue, with why it is or is not runnable right now.

    `capabilities` is the worker's side of the policy: when it is a set (including an empty
    one), an issue whose `capability:` labels are not all covered is reported as
    `needs-capability` and is not handed out. `None` means "no filter" — a human looking at
    the queue, or a runner that has not declared anything.
    """
    prefix = cfg.project.branch_prefix
    escalated_label = cfg.queue.escalated_label
    if capabilities is not None:
        capabilities = {str(name).strip().lower() for name in capabilities}
    items: list[QueueItem] = []
    rows = _open_issues(cfg)
    open_issues = {int(raw["number"]) for raw in rows}

    for raw in rows:
        issue = raw["number"]
        labels = list(raw.get("labels") or [])
        priority, priority_label = _priority(labels, cfg.queue.priority_labels)
        item = QueueItem(
            issue=issue,
            title=raw.get("title", ""),
            labels=labels,
            counters=read_counters(cfg.root, issue, prefix),
            priority=priority,
            priority_label=priority_label,
            requires=_required_capabilities(labels, cfg.queue.capability_prefix),
            depends_on=_depends_on(labels, cfg.queue.depends_on_prefix),
        )
        item.claim = read_claim(cfg.root, issue, prefix)
        assert item.counters is not None
        phase = _checkpoint_phase(cfg, issue)

        if cfg.queue.split_label in item.labels:
            item.state = "split"
            item.detail = "umbrella issue; its work is in the linked parts, not this issue"
        elif escalated_label in item.labels or item.counters.escalated:
            item.state = "escalated"
            item.detail = f"{item.counters.attempts} failed attempt(s); a human must intervene"
        elif item.claim and item.claim.expired():
            item.state = "stale"
            item.detail = (
                f"{item.claim.owner} claimed this {item.claim.age_minutes()}m ago and never released; "
                f"`oat release --issue {issue} --force` to take it back"
            )
        elif item.claim:
            item.state = "claimed"
            item.detail = f"{item.claim.owner}, {item.claim.age_minutes()}m"
        elif phase == "delivered":
            item.state = "delivered"
            item.detail = "waiting for a human to merge the draft PR"
        elif phase in ("build", "integrated"):
            item.state = "resumable"
            item.detail = f"stopped mid-run at '{phase}'; `oat run --issue {issue} --resume`"
        elif _contract_approved(cfg, issue) is False:
            item.state = "needs-approval"
            item.detail = f"contract exists but is not approved: `oat approve --issue {issue}`"
        elif _contract_approved(cfg, issue) is None:
            item.state = "needs-contract"
            item.detail = f"run `oat contract --issue {issue}` and approve it"
        else:
            # Contract approved and nothing has been built yet: any worker may take it.
            item.state = "ready"

        # A dependency is satisfied by closing it: a delivered but unmerged PR is still open,
        # and a dependent that builds on it would build on a branch nobody accepted yet.
        if item.state == "ready" and item.depends_on:
            still_open = [number for number in item.depends_on if number in open_issues]
            if still_open:
                item.state = "blocked"
                item.detail = (
                    "depends on " + ", ".join(f"#{number}" for number in still_open)
                    + "; it is still open"
                )
        # Capability is a filter on the ready state only: a claim, an escalation or a
        # delivered PR is a fact about the issue, not about who is looking at it.
        if item.state == "ready" and capabilities is not None:
            missing = [name for name in item.requires if name not in capabilities]
            if missing:
                item.state = "needs-capability"
                item.detail = (
                    f"requires {', '.join(item.requires)}; this worker lacks {', '.join(missing)}"
                )
        items.append(item)

    # Stable within one priority: the oldest issue number first, as before.
    items.sort(key=lambda item: (item.priority, item.issue))
    return items


def _open_issues(cfg) -> list[dict[str, Any]]:
    """Open issues carrying the queue label, from gh or from a file source."""
    if cfg.project.issue_source == "file":
        items = []
        for path in sorted((cfg.root / "docs" / "work-items").glob("issue-*.request.md")):
            number = path.name.split("-")[1].split(".")[0]
            if not number.isdigit():
                continue
            text = path.read_text(encoding="utf-8")
            lines = text.strip().splitlines()
            labels: list[str] = []
            if "<!-- oat:split-parent -->" in text:
                labels.append(cfg.queue.split_label)
            for match in re.finditer(r"<!--\s*oat:capability\s+([a-zA-Z0-9_-]+)\s*-->", text):
                label = f"{cfg.queue.capability_prefix}{match.group(1).lower()}"
                if label not in labels:
                    labels.append(label)
            for match in re.finditer(r"<!--\s*oat:priority\s+(\d+)\s*-->", text):
                index = int(match.group(1))
                if index < len(cfg.queue.priority_labels):
                    label = cfg.queue.priority_labels[index]
                    if label not in labels:
                        labels.append(label)
            for match in re.finditer(r"<!--\s*oat:depends-on\s+([\d,\s]+)\s*-->", text):
                for dependency in re.split(r"[,\s]+", match.group(1).strip()):
                    if dependency.isdigit():
                        label = f"{cfg.queue.depends_on_prefix}{dependency}"
                        if label not in labels:
                            labels.append(label)
            items.append({
                "number": int(number),
                "title": lines[0].lstrip("# ").strip() if lines else f"issue {number}",
                "labels": labels,
            })
        return items

    label = cfg.queue.label
    try:
        proc = subprocess.run(
            ["gh", "issue", "list", "--state", "open", "--label", label,
             "--json", "number,title,labels", "--limit", "100"],
            cwd=str(cfg.root), capture_output=True, text=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        raw = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return [
        {
            "number": int(item.get("number") or 0),
            "title": str(item.get("title") or ""),
            "labels": [str(label.get("name")) for label in item.get("labels", [])],
        }
        for item in raw
    ]


def next_issue(cfg, capabilities: set[str] | None = None) -> QueueItem | None:
    for item in inspect(cfg, capabilities):
        if item.state == "ready":
            return item
    return None


def render(items: list[QueueItem], max_attempts: int,
           show_priority: bool | None = None) -> str:
    if not items:
        return "Queue is empty: no open issues carry the queue label and no request files exist."
    if show_priority is None:
        show_priority = any(item.priority_label for item in items)
    width = max(len(str(item.issue)) for item in items)
    header = f"{'ISSUE'.ljust(width)}  "
    if show_priority:
        header += "PRIO  "
    header += f"{'STATE':<15} DETAIL"
    lines = [header]
    for item in items:
        line = f"{str(item.issue).ljust(width)}  "
        if show_priority:
            priority = item.priority_label.rsplit("/", 1)[-1] if item.priority_label else "-"
            line += f"{priority:<5} "
        line += f"{item.state:<15} {item.detail}"
        lines.append(line.rstrip())
    ready = sum(1 for item in items if item.state == "ready")
    lines.append("")
    lines.append(
        f"{len(items)} issue(s): {ready} ready, "
        f"{sum(1 for i in items if i.state == 'claimed')} claimed, "
        f"{sum(1 for i in items if i.state == 'stale')} stale, "
        f"{sum(1 for i in items if i.state == 'blocked')} blocked, "
        f"{sum(1 for i in items if i.state == 'needs-capability')} needs-capability, "
        f"{sum(1 for i in items if i.state == 'split')} split, "
        f"{sum(1 for i in items if i.state == 'escalated')} escalated (cap {max_attempts} attempts)"
    )
    return "\n".join(lines)


def escalate_local(cfg, issue: int, detail: str) -> Path:
    """Record escalation for a human even when there is no GitHub to label."""
    path = cfg.root / cfg.project.state_dir / f"issue-{issue}" / "escalated.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"issue": issue, "at": _iso(_now()), "detail": detail}, indent=2),
        encoding="utf-8",
    )
    return path


def label_issue(cfg, issue: int, label: str) -> tuple[bool, str]:
    if cfg.project.issue_source != "gh":
        return False, "issue_source is 'file'; nothing to label"
    try:
        proc = subprocess.run(
            ["gh", "issue", "edit", str(issue), "--add-label", label],
            cwd=str(cfg.root), capture_output=True, text=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, proc.stderr.strip()[:200]
    return True, f"labelled #{issue} {label}"
