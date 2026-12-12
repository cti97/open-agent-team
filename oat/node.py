"""`oat node`: run one item handed over by the night shift manager.

nsm's `command` executor (M8) starts a harness in an empty per-run directory with

    PATH, HOME, NSM_ITEM_ID, NSM_RUN_ID, NSM_TITLE, NSM_WORKDIR, NSM_BRIEF_FILE, NSM_ATTEMPT

and, when the claim carries a human's answer, the grant's action and note:

    NSM_APPROVED_ACTION, NSM_APPROVED_NOTE

The grant is action-scoped on purpose: a grant names one action, so `oat node` compares it
with `approve_contract` and ignores a grant for anything else. A requeue after a lost lease
carries no grant at all, which is how this harness can fail closed instead of guessing from
`NSM_ATTEMPT`. The outcome is read as:

    exit 0    finished
    exit 75   asks a human  (stdout scanned for "NSM-ESCALATE: <action> | <reason>")
    else      failed

Usage is optional and deliberately so: `NSM_USAGE.json` with `tokens_in`/`tokens_out`,
and *absent means unknown*, never zero — a day of harness work must not read as free.
This module obeys all of it, and refuses to run when an oat queue claim exists, because
the board and the queue must not both believe they own an item.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import queue as oat_queue
from .config import Config, load_config
from .pipeline import ApprovalRequired, Pipeline, PipelineError, RunOptions

ESCALATE_EXIT = 75
USAGE_FILE = "NSM_USAGE.json"
#: The one action this harness asks a board to approve: the contract gate.
CONTRACT_ACTION = "approve_contract"

ISSUE_PATTERNS = (
    re.compile(r"\bissue[- ]?#?(\d+)\b", re.IGNORECASE),
    re.compile(r"#(\d+)\b"),
)


class NodeError(RuntimeError):
    """The node cannot do what it was asked; the board records a failed run."""


@dataclass
class Invocation:
    item_id: str = ""
    run_id: str = ""
    title: str = ""
    attempt: int = 0
    brief_path: Path | None = None
    brief: str = ""
    workdir: Path | None = None
    #: The board's grant, as the action it names. nsm exports NSM_APPROVED_ACTION (and
    #: NSM_APPROVED_NOTE) on the claim that consumes a grant; a harness must compare the
    #: action, because a grant for a different action is a refusal, not a permission.
    approved_action: str = ""
    #: Legacy: a board that knows only "approved yes/no". Used only when no action is named.
    approved: bool = False


def read_invocation(environ: dict[str, str] | None = None, brief: str | None = None) -> Invocation:
    """Read what the board handed over. `brief` overrides the file, for tests."""
    env = environ if environ is not None else os.environ
    raw_path = env.get("NSM_BRIEF_FILE", "")
    if not raw_path and brief is None:
        raise NodeError(
            "oat node is meant to run as a night shift harness: NSM_BRIEF_FILE is not set. "
            "Use `oat run --issue N` for a local run, or start it through "
            "`nsm agent run --executor command --run-cmd 'oat node --repo <checkout>'`."
        )
    path = Path(raw_path) if raw_path else None
    if brief is not None:
        text = brief
    elif path is not None:
        text = path.read_text(encoding="utf-8")
    else:  # pragma: no cover - guarded above
        raise NodeError("the board handed over neither a brief file nor a brief")
    return Invocation(
        item_id=env.get("NSM_ITEM_ID", ""),
        run_id=env.get("NSM_RUN_ID", ""),
        title=env.get("NSM_TITLE", ""),
        attempt=int(env.get("NSM_ATTEMPT") or 0),
        brief_path=path,
        brief=text,
        workdir=Path(env["NSM_WORKDIR"]) if env.get("NSM_WORKDIR") else None,
        approved_action=env.get("NSM_APPROVED_ACTION", "").strip(),
        approved=str(env.get("NSM_APPROVED", "")).strip().lower() in ("1", "true", "yes"),
    )


def issue_from(*texts: str) -> int | None:
    """The issue number the item is about, taken from its title or its brief."""
    for text in texts:
        if not text:
            continue
        for pattern in ISSUE_PATTERNS:
            match = pattern.search(text)
            if match:
                return int(match.group(1))
    return None


def resolve_root(repo: str | None, environ: dict[str, str] | None = None) -> Path:
    env = environ if environ is not None else os.environ
    candidate = repo or env.get("OAT_REPO") or os.getcwd()
    root = Path(candidate).expanduser().resolve()
    if not (root / ".git").exists():
        raise NodeError(
            f"{root} is not a git repository. The board starts a harness in an empty per-run "
            "directory, so the checkout has to be named: `oat node --repo /path/to/checkout` "
            "(or set OAT_REPO)."
        )
    return root


def ensure_request(cfg: Config, issue: int, invocation: Invocation) -> Path | None:
    """A file-sourced issue may not have a request file yet: the item's brief is it."""
    if cfg.project.issue_source != "file":
        return None
    path = cfg.root / "docs" / "work-items" / f"issue-{issue}.request.md"
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    body = invocation.brief.strip() or invocation.title.strip()
    path.write_text(f"# {invocation.title.strip() or f'issue {issue}'}\n\n{body}\n", encoding="utf-8")
    return path


def _has_checkpoint(cfg: Config, issue: int) -> bool:
    path = cfg.root / cfg.project.state_dir / f"issue-{issue}" / "checkpoint.json"
    return path.exists()


def usage_payload(report) -> dict[str, int] | None:
    """What to tell the board about spend — or nothing, which it reads as unknown."""
    tokens = getattr(report, "tokens", None) or {}
    if tokens.get("source") != "reported":
        return None
    prompt = int(tokens.get("prompt") or 0)
    completion = int(tokens.get("completion") or 0)
    if prompt == 0 and completion == 0:
        # The endpoint answered without a usage block. Writing zeros here would be a
        # claim that the run was free; omitting the file says "nobody counted".
        return None
    return {"tokens_in": prompt, "tokens_out": completion}


def escalate(action: str, reason: str, limit: int = 400) -> str:
    """The one line the board parses.

    One line because nsm reads it line by line; bounded because the operator reads it
    on an approvals page next to the decision, not as an essay.
    """
    one_line = " ".join(str(reason).split())
    if len(one_line) > limit:
        one_line = one_line[: limit - 1].rstrip() + "…"
    return f"NSM-ESCALATE: {action} | {one_line}"


def run(
    cfg: Config,
    invocation: Invocation,
    *,
    provider,
    issue: int,
    base: str | None,
    yes: bool,
    publish: bool,
    dry_run: bool,
    gh: str,
    approve_on_retry: bool = False,
    out=print,
) -> int:
    prefix = cfg.project.branch_prefix
    holder = oat_queue.read_claim(cfg.root, issue, prefix)
    if holder and not holder.expired():
        raise NodeError(
            f"issue #{issue} is claimed by the oat queue ({holder.owner}, {holder.age_minutes()}m ago). "
            "The board and the queue must not both drive this repo: release it with "
            f"`oat release --issue {issue} --force` before running it as a board item."
        )

    options = RunOptions(
        issue=issue,
        base=base,
        # A grant is action-scoped: only "approve_contract" answers the question this run
        # asks. A bare NSM_APPROVED is a legacy board that named no action, so it may
        # answer; a requeued item with no grant at all (a lost lease) gets nothing and
        # escalates again, which is the fail-closed answer.
        yes=(
            yes
            or invocation.approved_action == CONTRACT_ACTION
            or (invocation.approved and not invocation.approved_action)
            or (approve_on_retry and invocation.attempt > 1)
        ),
        # A second attempt resumes when there is something to resume: the checkpoint is
        # on its own ref, so this works from a different machine too. A retry that died
        # before writing one starts cleanly instead of refusing to run.
        resume=bool(invocation.attempt and invocation.attempt > 1 and _has_checkpoint(cfg, issue)),
        publish=publish,
        dry_run=dry_run,
    )
    pipeline = Pipeline(cfg, provider, options, gh=gh)
    try:
        report = pipeline.run()
    except ApprovalRequired as exc:
        out(escalate(CONTRACT_ACTION, str(exc)))
        _write_usage(invocation, None, out)
        return ESCALATE_EXIT
    except PipelineError as exc:
        out(f"oat: {exc}")
        _write_usage(invocation, getattr(pipeline, "report", None), out)
        return 1
    except KeyboardInterrupt:  # pragma: no cover - the board kills the process group
        out(escalate("resume_the_run", "the harness was interrupted before it finished"))
        return ESCALATE_EXIT

    _write_usage(invocation, report, out)
    out(
        f"issue #{issue}: phase={report.phase} candidate={(report.candidate or '-')[:7]} "
        f"verdict={report.verdict or '-'} holdouts="
        f"{sum(1 for item in report.holdouts if item.get('passed'))}/{len(report.holdouts)} "
        f"pr={report.pr_url or '(not opened)'}"
    )
    return 0


def _write_usage(invocation: Invocation, report, out) -> None:
    """Write the board's usage file, or say plainly why there is none."""
    payload = usage_payload(report) if report is not None else None
    if invocation.workdir is None:
        return
    if payload is None:
        out("token accounting: unknown (the endpoint reported no usage; no NSM_USAGE.json written)")
        return
    try:
        path = Path(invocation.workdir) / USAGE_FILE
        path.write_text(json.dumps(payload), encoding="utf-8")
        out(f"token accounting: {payload['tokens_in']} in / {payload['tokens_out']} out")
    except OSError as exc:  # pragma: no cover - the board owns the directory
        out(f"token accounting: unknown ({exc})")


def load(repo: str | None, config_path: str | None = None, environ: dict[str, str] | None = None):
    root = resolve_root(repo, environ)
    return load_config(config_path or (root / "oat.toml"), root=root)


def summary(invocation: Invocation, issue: int) -> str:
    return (
        f"item {invocation.item_id or '(unnamed)'} run {invocation.run_id or '(unnamed)'} "
        f"attempt {invocation.attempt} -> issue #{issue}"
    )
