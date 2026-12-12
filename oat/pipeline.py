"""The pipeline: contract → parallel worktrees → integration → verification → draft PR.

Orchestration is deterministic code, not a model's plan. The models decide
*inside* each phase (how to decompose, how to implement, what to flag in review),
which is what keeps weaker open-weight models inside the rails.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import WORKER_ROLES, log
from . import holdouts as oat_holdouts
from .agent import Agent, AgentResult, Budget
from .config import Config
from .contract import (
    Contract,
    contract_path,
    from_plan,
    parse,
    render_task_prompt,
    set_approved,
    validate,
    write,
)
from .deliver import (
    build_pr_body,
    create_or_update_pr,
    preflight,
    push_branch,
)
from .gitutils import (
    changed_files,
    commit_all,
    ensure_ignored,
    head_sha,
    is_clean,
    rev_parse,
    short,
    try_git,
)
from .handoff import Handoff, collect, ownership_violations, save
from .integrate import integrate
from .providers import Provider, extract_json_object
from .roles import SPECS
from .state import Checkpoint, StateStore, fetch_checkpoint, push_checkpoint, state_ref
from .tools import ToolContext
from .verify import (
    CheckResult,
    Verdict,
    all_passed,
    false_confidence_warnings,
    parse_verdict,
    route_findings,
    run_checks,
)
from .worktree import Worktree, WorktreeManager

INTEGRATION_NAME = "integration"


class PipelineError(RuntimeError):
    exit_code = 1


class ApprovalRequired(PipelineError):
    exit_code = 2


@dataclass
class RunOptions:
    issue: int
    base: str | None = None
    yes: bool = False
    resume: bool = False
    publish: bool = True
    contract_only: bool = False
    max_repairs: int | None = None
    dry_run: bool = False


@dataclass
class RunReport:
    issue: int
    branch: str
    phase: str = "start"
    candidate: str = ""
    verdict: str = ""
    pr_url: str = ""
    body_path: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)
    holdouts: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    #: prompt/completion tokens plus where the number came from. "unknown" is a real
    #: answer: an endpoint that reports no usage must not be recorded as free work.
    tokens: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "branch": self.branch,
            "phase": self.phase,
            "candidate_sha": self.candidate,
            "review_verdict": self.verdict,
            "pr_url": self.pr_url,
            "pr_body": self.body_path,
            "checks": self.checks,
            "holdouts": self.holdouts,
            "findings": self.findings,
            "notes": self.notes,
            "errors": self.errors,
            "tokens": self.tokens,
        }

    def markdown(self) -> str:
        checks = "\n".join(
            f"| `{item.get('command', '')}` | {item.get('exit_code', '')} |" for item in self.checks
        ) or "| _(none)_ | |"
        notes = "\n".join(f"- {note}" for note in self.notes) or "- none"
        errors = "\n".join(f"- {error}" for error in self.errors)
        hidden = "\n".join(
            f"- {item.get('name', item.get('id', '?'))}: "
            f"{'pass' if item.get('passed') else 'fail'}"
            for item in self.holdouts
        ) or "- none"
        return (
            f"# Run report — issue #{self.issue}\n\n"
            f"- phase reached: **{self.phase}**\n"
            f"- integration branch: `{self.branch}`\n"
            f"- candidate SHA: `{self.candidate or '(none)'}`\n"
            f"- review verdict: **{self.verdict or '(not reviewed)'}**\n"
            f"- draft PR: {self.pr_url or '(not opened)'}\n"
            f"- PR body: `{self.body_path or '(not written)'}`\n\n"
            f"## Checks\n\n| command | exit |\n|---|---|\n{checks}\n\n"
            f"## Hidden holdout checks\n\n{hidden}\n\n"
            f"## Notes\n\n{notes}\n" + (f"\n## Errors\n\n{errors}\n" if errors else "")
        )


class Pipeline:
    def __init__(self, config: Config, provider: Provider, options: RunOptions, *, gh: str = "gh") -> None:
        self.config = config
        self.provider = provider
        self.options = options
        # A path like ../bin/gh must not be re-resolved against the worktree cwd later.
        self.gh = os.path.abspath(gh) if os.sep in gh else gh
        self.root = config.root
        self.issue = options.issue
        self.state = StateStore(self.root / config.project.state_dir)
        self.manager = WorktreeManager(
            self.root, self.root / config.project.worktree_dir, config.project.branch_prefix, self.issue
        )
        self.budget = Budget(
            max_turns=config.limits.max_total_turns,
            max_cost_usd=config.limits.max_cost_usd,
            price_in_per_mtok=config.provider.price_in_per_mtok,
            price_out_per_mtok=config.provider.price_out_per_mtok,
        )
        self.had_local_state = self.state.path(self.issue).exists()
        self.cp: Checkpoint = self.state.load(self.issue) or Checkpoint(issue=self.issue)
        self.cp.base_branch = options.base or self.cp.base_branch or config.project.base_branch
        self.branch = f"{config.project.branch_prefix}/issue-{self.issue}"
        self.integration: Worktree | None = None
        self.contract: Contract | None = None
        self.handoffs: list[Handoff] = []
        self.report = RunReport(issue=self.issue, branch=self.branch)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # Entry point
    # ------------------------------------------------------------------ #
    def run(self) -> RunReport:
        log.phase("prepare", f"issue #{self.issue} on {self.branch}")
        self._prepare()

        if self.options.contract_only:
            self.phase_contract()
            self.report.phase = "contract"
            self.persist_report()
            return self.report

        self.phase_contract()
        self.phase_build()
        self.phase_verify()
        self.phase_deliver()
        self.persist_report()
        return self.report

    def persist_report(self) -> Path:
        """Keep the report as data, not just prose: `oat feedback` reads this."""
        stats = self.budget.stats()
        prompt = int(stats.get("prompt_tokens") or 0)
        completion = int(stats.get("completion_tokens") or 0)
        self.report.tokens = {
            "prompt": prompt,
            "completion": completion,
            "turns": int(stats.get("turns") or 0),
            # Zero means "the endpoint told us nothing", not "free": an nsm node must be
            # able to say `unknown` to the board, and this is the only place that knows.
            "source": "reported" if (prompt or completion) else "unknown",
        }
        path = self.state.artifact(self.issue, "report.json")
        path.write_text(json.dumps(self.report.to_dict(), indent=2), encoding="utf-8")
        return path

    # ------------------------------------------------------------------ #
    # Preparation
    # ------------------------------------------------------------------ #
    def _prepare(self) -> None:
        if not (self.root / ".git").exists():
            raise PipelineError(f"{self.root} is not a git repository")
        ensure_ignored(self.root, ".agent/")
        if not is_clean(self.root):
            log.warn("main checkout has uncommitted changes; the team works from commits, not from your working copy")

        self._refresh_state()

        if self.options.resume and not self.had_local_state:
            # A fresh runner has no local checkpoint: rebuild it from the state ref.
            recovered = fetch_checkpoint(
                self.root, state_ref(self.config.project.branch_prefix, self.issue),
                self.state.path(self.issue),
            )
            if recovered:
                self.cp = recovered
                log.info(f"recovered checkpoint from origin at phase '{self.cp.phase}'")
                self._refresh_state()

        if self.options.resume:
            if not self.cp.integration_branch:
                raise PipelineError("nothing to resume: no checkpoint records an integration branch")
            self.branch = self.cp.integration_branch
            self.report.branch = self.branch
            if try_git(self.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}")[0] != 0:
                code, _, err = try_git(
                    self.root, "fetch", "origin", f"{self.branch}:{self.branch}", timeout=600
                )
                if code != 0:
                    raise PipelineError(
                        f"cannot resume: branch {self.branch} is neither local nor on origin ({err[:200]})"
                    )
                log.info(f"fetched {self.branch} from origin")
            if self.cp.reached("integrated"):
                self.handoffs = self._load_handoffs()
            self.integration = self.manager.create_named(INTEGRATION_NAME, self.branch, self.cp.base_sha or "HEAD")
            log.info(f"resuming at phase '{self.cp.phase}'")
            return

        if self.cp.reached("contract") and self.cp.integration_branch:
            raise PipelineError(
                f"issue #{self.issue} already has a run at phase '{self.cp.phase}'. "
                "Pass --resume to continue, or run `oat clean --issue "
                f"{self.issue}` first."
            )

        base = self.cp.base_branch
        base_ref = base
        code, _, _ = try_git(self.root, "rev-parse", "--verify", f"origin/{base}")
        if code == 0:
            base_ref = f"origin/{base}"
        self.cp.base_sha = rev_parse(self.root, base_ref)
        self.cp.integration_branch = self.branch
        self.cp.advance("start", base_sha=self.cp.base_sha, integration_branch=self.branch)
        self.integration = self.manager.create_named(INTEGRATION_NAME, self.branch, self.cp.base_sha)
        self._save_state()
        log.info(f"baseline {short(self.cp.base_sha)} from {base_ref}")

    def _refresh_state(self) -> None:
        self.report.phase = self.cp.phase
        self.report.candidate = self.cp.candidate_sha

    def _publish_branch(self) -> None:
        """Keep the integration branch on origin so a lost runner can resume."""
        if not (self.options.publish and not self.options.dry_run) or self.integration is None:
            return
        code, _, err = try_git(
            self.integration.path, "push", "--set-upstream", "origin", self.branch, timeout=600
        )
        if code != 0:
            log.warn(f"could not push {self.branch}: {err[:200]}")

    def _save_state(self) -> None:
        self.state.save(self.cp)
        self.report.phase = self.cp.phase
        self.report.candidate = self.cp.candidate_sha or self.report.candidate
        self._publish_branch()
        if self.options.publish and not self.options.dry_run:
            ok, detail = push_checkpoint(
                self.root, self.cp, state_ref(self.config.project.branch_prefix, self.issue)
            )
            if not ok:
                log.warn(f"could not persist checkpoint remotely: {detail[:200]}")

    def _load_handoffs(self) -> list[Handoff]:
        path = self.state.artifact(self.issue, "handoffs.json")
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        handoffs = []
        for item in raw:
            handoffs.append(
                Handoff(
                    role=item.get("role", ""),
                    task_id=item.get("task", ""),
                    branch=item.get("branch", ""),
                    worktree=item.get("worktree", ""),
                    start_sha=item.get("starting_sha", ""),
                    head_sha=(item.get("commit_shas") or [""])[-1],
                    commits=item.get("commit_shas") or [],
                    changed_files=item.get("changed_files") or [],
                    summary=item.get("summary", ""),
                    checks=item.get("checks") or [],
                    blockers=item.get("blockers") or [],
                )
            )
        return handoffs

    # ------------------------------------------------------------------ #
    # Phase 1–2: contract
    # ------------------------------------------------------------------ #
    def phase_contract(self) -> Contract:
        if self.contract:
            return self.contract
        if not self.integration:
            raise PipelineError("integration worktree is not ready")

        # The contract is committed on the integration branch, inside the integration
        # worktree, so it is present in every worker's starting tree (and in a fresh
        # clone that fetched the branch).
        path = contract_path(self.integration.path, self.issue)
        if not path.exists():
            legacy = contract_path(self.root, self.issue)  # pre-worktree checkout
            if legacy.exists():
                path = legacy

        if self.cp.contract_path and Path(self.cp.contract_path).exists():
            path = Path(self.cp.contract_path)
        if self.cp.reached("contract") and path.exists():
            self.contract = parse(path)
            self.cp.contract_path = str(path)
            log.info(f"using existing contract {path}")
            if not self.contract.approved:
                self._approval_gate()
            return self.contract

        log.phase("contract", "architect is decomposing the issue")
        issue_text = self._issue_text()
        prompt = (
            f"Decompose GitHub issue #{self.issue} into implementation tasks for the team.\n\n"
            "Step 1: read the repository (README, manifests, existing tests, CI) to know the stack "
            "and the checks that already run.\n"
            "Step 2: decide the acceptance criteria that prove this issue is solved.\n"
            "Step 3: split the work into 2–4 tasks, each owned by exactly one of "
            f"{', '.join(WORKER_ROLES)}. Assign disjoint files. Name dependencies by task id.\n"
            "Step 4: author 2–4 hidden holdout checks: shell commands that verify the acceptance "
            "criteria by BEHAVIOUR (import the module and exercise it, run a CLI, hit an endpoint). "
            "They run once, in a clean checkout, after the build, and the engineers never see them. "
            "Write them for the finished code as specified by the issue — not for any particular "
            "implementation. A holdout may be a pytest invocation, but it must not depend on a test "
            "file the implementers wrote. Each command must run non-interactively from the "
            "repository root and exit 0 when the behaviour holds: prefer `python -m pytest -q "
            "<node id>` or a short `python -c` one-liner; never put multi-line blocks (try/except, "
            "def, for) inside `python -c`, and never rely on shell quoting tricks.\n"
            "Step 5: call `submit_plan` with the structured contract, including `holdouts`.\n\n"
            "You have read-only tools in this phase: you cannot edit files, run commands or "
            "implement the change. You are producing the plan only. Every task needs at least one "
            "owned file path; ownership must be disjoint across tasks. If the issue is too vague to "
            "plan (no acceptance criteria, no clear owner of the files), put the questions in "
            "`open_questions` and leave tasks empty rather than guessing.\n\n"
            f"--- ISSUE #{self.issue} ---\n{issue_text}\n--- END ISSUE ---"
        )
        result = self._run_agent(
            "architect", self.integration.path, prompt, branch=self.branch,
            start_sha=head_sha(self.integration.path), allow_write=True, allow_bash=True,
        )
        plan = result.payload or extract_json_object(result.summary) or {}
        if not plan and result.transcript:
            plan = extract_json_object(str(result.transcript[-1].get("content", ""))) or {}
        if not plan:
            raise PipelineError(f"architect returned no plan (summary: {result.summary[:300]})")

        contract = from_plan(plan, self.issue)
        problems = validate(contract)
        if problems:
            log.warn("contract rejected: " + "; ".join(problems))
            contract, plan = self._retry_contract(contract, plan, problems, issue_text)

        write(contract, path)
        commit_all(self.integration.path, f"contract: issue #{self.issue} — {contract.title}")
        self._author_holdouts(plan)
        self.contract = contract
        self.cp.advance("contract", contract_path=str(path), batch_start_sha=head_sha(self.integration.path))
        self._save_state()
        log.info(f"contract written to {path.relative_to(self.root)}")
        self._approval_gate()
        return contract

    def _retry_contract(self, contract: Contract, plan: dict, problems: list[str],
                        issue_text: str) -> tuple[Contract, dict]:
        feedback = (
            "Your previous plan was rejected by the contract validator.\n\n"
            "Previous plan (JSON):\n```json\n"
            + json.dumps(plan, indent=2, ensure_ascii=False)[:6000]
            + "\n```\n\nProblems:\n"
            + "\n".join(f"- {problem}" for problem in problems)
            + "\n\nReturn a corrected complete plan via `submit_plan`. Keep what was right; fix only "
            "what the validator rejected. Every task needs concrete file paths from this repository, "
            "and no file may be owned by two tasks. Example task shape:\n"
            '{"id": "T1", "role": "backend-engineer", "title": "...", "brief": "...", '
            '"files": ["src/module.py"], "depends_on": [], "checks": ["pytest -q"]}'
        )
        result = self._run_agent(
            "architect", self.integration.path, f"{feedback}\n\n--- ISSUE ---\n{issue_text}",
            branch=self.branch, start_sha=head_sha(self.integration.path), allow_write=False, allow_bash=False,
        )
        plan = result.payload or extract_json_object(result.summary) or {}
        retried = from_plan(plan, self.issue) if plan else contract
        remaining = validate(retried)
        if remaining:
            raise PipelineError("contract is still invalid: " + "; ".join(remaining))
        return retried, (plan or contract.to_plan())

    def _author_holdouts(self, plan: dict) -> None:
        """Store the hidden checks outside every worker's reach.

        Authored now, before any code exists, so they cannot encode a
        particular implementation. Kept out of the contract file on purpose:
        the contract is committed to the branch every worker checks out.
        """
        parsed = oat_holdouts.parse(plan)
        rejected = oat_holdouts.problems(parsed)
        if rejected:
            log.warn("holdout checks rejected: " + "; ".join(rejected))
        holdouts = oat_holdouts.acceptable(parsed)
        oat_holdouts.store(self.root, self.issue, holdouts)
        if not holdouts:
            note = "no hidden holdout checks were authored; evaluation independence is not enforced"
            self.report.notes.append(note)
            log.warn(note)
        else:
            log.info(
                f"{len(holdouts)} hidden holdout check(s) stored in "
                f"{oat_holdouts.path(self.root, self.issue).relative_to(self.root)}"
            )
        if self.options.publish and not self.options.dry_run:
            ok, detail = oat_holdouts.push(self.root, self.issue, self.config.project.branch_prefix)
            if not ok:
                log.warn(f"could not push the holdouts ref: {detail[:200]}")

    def _load_holdouts(self) -> list[oat_holdouts.Holdout]:
        holdouts = oat_holdouts.load(self.root, self.issue)
        if holdouts:
            return holdouts
        if self.options.resume:
            recovered = oat_holdouts.fetch(self.root, self.issue, self.config.project.branch_prefix)
            if recovered:
                log.info(f"recovered {len(recovered)} hidden holdout check(s) from origin")
                return recovered
        return []

    def _approval_gate(self) -> None:
        assert self.contract is not None
        if self.contract.approved:
            self.cp.advance("approved", approved=True, batch_start_sha=self.contract_head())
            self._save_state()
            return
        if not self.options.yes:
            hidden = oat_holdouts.load(self.root, self.issue)
            extra = (
                f"\n  {len(hidden)} hidden holdout check(s) are stored outside the worktrees"
                f" (`oat holdouts --issue {self.issue}` to read them)."
                if hidden
                else "\n  no hidden holdout checks were authored for this contract."
            )
            raise ApprovalRequired(
                f"contract for issue #{self.issue} needs approval:\n"
                f"  {self.cp.contract_path}\n"
                f"{extra}\n\n"
                "Review it, then run either:\n"
                f"  oat approve --issue {self.issue}\n"
                f"  oat run --issue {self.issue} --resume --yes"
            )
        assert self.integration is not None
        set_approved(Path(self.cp.contract_path), True)
        commit_all(self.integration.path, f"contract: approve issue #{self.issue}")
        self.contract = parse(Path(self.cp.contract_path))
        self.cp.advance("approved", approved=True, batch_start_sha=head_sha(self.integration.path))
        self._save_state()
        log.info("contract auto-approved (--yes)")

    def contract_head(self) -> str:
        assert self.integration is not None
        return head_sha(self.integration.path)

    # ------------------------------------------------------------------ #
    # Phase 3–4: parallel implementation and integration
    # ------------------------------------------------------------------ #
    def phase_build(self) -> None:
        contract = self.phase_contract()
        assert self.integration is not None
        if self.cp.reached("integrated"):
            log.info("build and integration already complete")
            self.handoffs = self._load_handoffs() or self.handoffs
            return

        log.phase("build", "workers in isolated worktrees")
        if not is_clean(self.integration.path):
            raise PipelineError("integration checkout is dirty before the build starts")

        pending = [task for task in contract.ordered_tasks() if task.role in WORKER_ROLES]
        if not pending:
            raise PipelineError("the contract has no implementation tasks")

        completed: set[str] = set()
        while pending:
            ready = [task for task in pending if all(dep in completed for dep in task.depends_on)]
            if not ready:
                raise PipelineError("dependency deadlock between tasks: " + ", ".join(t.id for t in pending))
            start_sha = head_sha(self.integration.path)
            log.info(f"batch of {len(ready)} from {short(start_sha)}: {', '.join(t.id for t in ready)}")

            results = self._run_workers(ready, start_sha)
            batch: list[Handoff] = []
            for task in ready:
                result, worktree = results[task.id]
                batch.append(collect(worktree.path, task, worktree.branch, start_sha, result))

            for handoff in batch:
                task = contract.task(handoff.task_id)
                violations = ownership_violations(handoff, task.files)
                if violations:
                    note = f"{handoff.task_id} ({handoff.role}) edited files it does not own: {', '.join(violations)}"
                    log.warn(note, handoff.role)
                    self.report.notes.append(note)
                if handoff.blockers:
                    log.warn(f"{handoff.task_id} reported blockers: {'; '.join(handoff.blockers)}", handoff.role)
                self.handoffs.append(handoff)

            save(self.handoffs, self.state.artifact(self.issue, "handoffs.json"))

            integration = integrate(
                self.integration.path, batch, [task.id for task in ready]
            )
            if not integration.clean:
                self.cp.integration = integration.to_dict()
                self.cp.candidate_sha = integration.sha
                self._save_state()
                raise PipelineError(
                    "integration conflict; nothing was guessed.\n"
                    + "\n".join(integration.conflicts)
                    + (f"\nconflicting files: {', '.join(integration.conflict_files)}"
                       if integration.conflict_files else "")
                )
            self.cp.integration = integration.to_dict()
            completed |= {task.id for task in ready}
            pending = [task for task in pending if task.id not in completed]

        candidate = head_sha(self.integration.path)
        self.cp.advance("integrated", candidate_sha=candidate, workers={
            handoff.task_id: handoff.head_sha for handoff in self.handoffs
        })
        self._save_state()
        log.info(f"integrated candidate {short(candidate)}")

    def _run_workers(self, tasks, start_sha: str) -> dict[str, tuple[AgentResult, Worktree]]:
        contract = self.contract
        assert contract is not None
        results: dict[str, tuple[AgentResult, Worktree]] = {}
        max_workers = max(1, min(self.config.limits.parallel_workers, len(tasks)))

        def work(task) -> None:
            worktree = self.manager.create(task.role, task.id, start_sha)
            prompt = render_task_prompt(
                contract, task, f"docs/work-items/issue-{self.issue}.md", start_sha
            )
            result = self._run_agent(
                task.role, worktree.path, prompt, branch=worktree.branch, start_sha=start_sha,
                allow_write=True, allow_bash=True, tag=task.id,
            )
            if not is_clean(worktree.path):
                sha = commit_all(worktree.path, f"agent({task.role}): {task.title} ({task.id})")
                if sha:
                    log.info(f"committed leftover work as {short(sha)}", task.role)
            with self._lock:
                results[task.id] = (result, worktree)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(work, task) for task in tasks]
            for future in concurrent.futures.as_completed(futures):
                future.result()

        for task in tasks:
            result, _ = results[task.id]
            if not result.ok:
                raise PipelineError(
                    f"{task.role} failed on {task.id}: {result.error or result.summary[:200]}"
                )
        return results

    # ------------------------------------------------------------------ #
    # Phase 5: verification, review, repair
    # ------------------------------------------------------------------ #
    def phase_verify(self) -> None:
        assert self.integration is not None
        contract = self.phase_contract()
        if self.cp.reached("verified") and self.cp.candidate_sha:
            log.info("verification already recorded for " + short(self.cp.candidate_sha))
            self.report.verdict = str(self.cp.verdict.get("verdict", ""))
            self.report.checks = self.cp.checks
            self.report.holdouts = self.cp.holdouts
            return

        max_repairs = self.options.max_repairs
        if max_repairs is None:
            max_repairs = self.config.limits.max_repair_cycles

        candidate = head_sha(self.integration.path)
        if not is_clean(self.integration.path):
            raise PipelineError("integration checkout is dirty before verification")

        while True:
            log.phase("verify", f"candidate {short(candidate)} (repair cycle {self.cp.repair_cycle})")
            verify_wt = self.manager.create_detached(f"verify-{short(candidate)}", candidate)
            checks = run_checks(
                verify_wt.path, self.config.all_checks(), self.config.limits.bash_timeout_s
            )
            checks_ok = all_passed(checks) if checks else True
            if not checks:
                self.report.notes.append("no checks configured; verification rests on the review alone")
            for result in checks:
                log.info(f"check `{result.command}` -> exit {result.exit_code}")

            # The one thing no worker has seen: checks authored before the code existed.
            authored = self._load_holdouts()
            holdout_results = oat_holdouts.run(
                verify_wt.path, authored, self.config.limits.bash_timeout_s
            )
            holdouts_ok = oat_holdouts.all_passed(holdout_results) if holdout_results else True
            holdout_summary = oat_holdouts.summary(holdout_results)
            for result in holdout_results:
                state = "pass" if result.passed else f"FAIL (exit {result.exit_code})"
                log.info(f"holdout {result.holdout_id} '{result.name}' -> {state}")
            if holdout_results:
                log.info(holdout_summary)
            broken = oat_holdouts.malformed(holdout_results)
            self._write_holdout_evidence(holdout_results, authored, candidate)

            if broken:
                # A check that cannot run is a contract defect. Grading the build with it
                # would blame the engineers for the Architect's syntax error, and skipping
                # it would silently weaken the gate.
                self.cp.holdouts = oat_holdouts.to_checkpoint(holdout_results)
                self._save_state()
                raise PipelineError(
                    "held-out check(s) are malformed and cannot grade this build: "
                    + "; ".join(broken)
                    + f"\nInspect with `oat holdouts --issue {self.issue}`, fix the contract "
                    "(re-run `oat clean --issue N --yes --state`, then `oat run`), and resume. "
                    f"Detail: {self.state.artifact(self.issue, 'holdouts-' + short(candidate) + '.md')}"
                )

            evidence = self._test_evidence(contract, verify_wt, candidate, checks)
            verdict = self._review(contract, verify_wt, candidate, checks, evidence, holdout_summary)
            self.report.findings = [
                finding for finding in (verdict.findings or []) if isinstance(finding, dict)
            ]

            for warning in false_confidence_warnings(checks, verdict, changed_files(verify_wt.path, self.cp.base_sha)):
                self.report.notes.append(warning)

            if checks_ok and holdouts_ok and verdict.passed:
                self.cp.advance(
                    "verified",
                    candidate_sha=candidate,
                    checks=[c.to_dict() for c in checks],
                    holdouts=oat_holdouts.to_checkpoint(holdout_results),
                    verdict=verdict.to_dict(),
                    repair_cycle=self.cp.repair_cycle,
                )
                self.report.checks = [c.to_dict() for c in checks]
                self.report.holdouts = oat_holdouts.to_checkpoint(holdout_results)
                self.report.verdict = verdict.verdict
                self._save_state()
                log.info(f"verified {short(candidate)}: PASS")
                return

            self.report.notes.append(
                f"verification failed on {short(candidate)}: checks={'pass' if checks_ok else 'fail'}, "
                f"holdouts={'pass' if holdouts_ok else 'fail'}, review={verdict.verdict}"
            )
            if self.cp.repair_cycle >= max_repairs:
                self.cp.checks = [c.to_dict() for c in checks]
                self.cp.holdouts = oat_holdouts.to_checkpoint(holdout_results)
                self.cp.verdict = verdict.to_dict()
                self._save_state()
                raise PipelineError(
                    f"verification failed after {self.cp.repair_cycle} repair cycle(s); "
                    f"checks={'pass' if checks_ok else 'fail'}, "
                    f"holdouts={'pass' if holdouts_ok else 'fail'}, review={verdict.verdict}. "
                    f"See {self.state.artifact(self.issue, 'report.md')}"
                )

            self.cp.repair_cycle += 1
            self.cp.holdouts = oat_holdouts.to_checkpoint(holdout_results)
            candidate = self._repair(contract, candidate, checks, verdict, holdout_results)
            self._save_state()

    def _write_holdout_evidence(self, results: list[oat_holdouts.HoldoutResult],
                                authored: list[oat_holdouts.Holdout], candidate: str) -> None:
        """Full detail (commands, output) stays local; only pass/fail is published."""
        by_id = {holdout.id: holdout for holdout in authored}
        path = self.state.artifact(self.issue, f"holdouts-{short(candidate)}.md")
        path.write_text(
            f"# Hidden holdout evidence for {candidate}\n\n"
            + oat_holdouts.render_evidence(results, by_id),
            encoding="utf-8",
        )

    def _test_evidence(self, contract: Contract, worktree: Worktree, candidate: str,
                       checks: list[CheckResult]) -> str:
        check_lines = "\n".join(
            f"- `{c.command}` → exit {c.exit_code}\n  {c.output.splitlines()[:12]}" for c in checks
        ) or "- (no deterministic checks configured)"
        prompt = (
            f"Verify the integrated implementation of issue #{contract.issue} at commit {candidate}.\n"
            "You must NOT modify source code or tests in this workspace: this is verification only.\n\n"
            "Acceptance criteria:\n"
            + "\n".join(f"- {item}" for item in contract.acceptance_criteria)
            + f"\n\nDeterministic checks already run in this checkout:\n{check_lines}\n\n"
            "Do this:\n"
            "1. Run any additional command needed to exercise each acceptance criterion yourself.\n"
            "2. Report, per criterion, whether it holds, and the command/output that proves it.\n"
            "3. Report commands with their exit codes, and any blocker explicitly.\n"
            "Finish with `done`, listing blockers if any criterion is unproven."
        )
        result = self._run_agent(
            "test-engineer", worktree.path, prompt, branch="(detached)", start_sha=candidate,
            allow_write=False, allow_bash=True, tag="verify",
        )
        if not is_clean(worktree.path):
            log.warn("test engineer changed files during verification; reverting them", "test-engineer")
            try_git(worktree.path, "checkout", "--", ".")
        evidence_path = self.state.artifact(self.issue, f"evidence-{short(candidate)}.md")
        evidence_path.write_text(
            f"# Verification evidence for {candidate}\n\n"
            f"## Deterministic checks\n{check_lines}\n\n## Test engineer\n{result.summary}\n\n"
            f"## Claimed checks\n{json.dumps(result.payload.get('checks', []), indent=2)}\n\n"
            f"## Blockers\n{json.dumps(result.payload.get('blockers', []), indent=2)}\n",
            encoding="utf-8",
        )
        return result.summary + ("\nBlockers: " + "; ".join(result.blockers) if result.blockers else "")

    def _review(self, contract: Contract, worktree: Worktree, candidate: str,
                checks: list[CheckResult], evidence: str, holdout_summary: str = "") -> Verdict:
        changed = changed_files(worktree.path, self.cp.base_sha)
        check_lines = "\n".join(f"- `{c.command}` → exit {c.exit_code}" for c in checks) or "- (none)"
        hidden = (
            f"\n\nHidden acceptance checks (authored before the build, run by the harness):\n"
            f"- {holdout_summary}\n"
            "Their commands are withheld on purpose. If one failed, the behaviour it covers does not hold."
            if holdout_summary
            else ""
        )
        prompt = (
            f"Review the integrated change for issue #{contract.issue} at commit {candidate}.\n"
            "You can read, search and diff; you cannot modify anything.\n\n"
            f"The contract is at {Path(self.cp.contract_path).name} (docs/work-items/). Read it.\n\n"
            "Acceptance criteria:\n"
            + "\n".join(f"- {item}" for item in contract.acceptance_criteria)
            + f"\n\nChanged files:\n" + "\n".join(f"- {path}" for path in changed)
            + f"\n\nChecks (executed by the harness):\n{check_lines}"
            + hidden
            + f"\n\nTest engineer's evidence:\n{evidence[:6000]}"
            + "\n\nLook for: unmet acceptance criteria, regressions, security problems, "
            "ownership violations, tests weakened to pass, and evidence that does not match the code.\n"
            f"Use `diff` with base {self.cp.base_sha} to see the whole change.\n"
            "Finish by calling `submit_verdict` with verdict PASS or CHANGES_REQUESTED, "
            f"reviewed_sha = {candidate}, and specific findings (file, problem, consequence, required_fix)."
        )
        result = self._run_agent(
            "code-reviewer", worktree.path, prompt, branch="(detached)", start_sha=candidate,
            allow_write=False, allow_bash=False, tag="review",
        )
        verdict = parse_verdict(result.payload, result.summary)
        if not verdict.reviewed_sha:
            verdict.reviewed_sha = candidate
        if verdict.reviewed_sha[:7] != candidate[:7]:
            log.warn(
                f"reviewer cited {short(verdict.reviewed_sha)} but the candidate is {short(candidate)}; "
                "treating the verdict as bound to the candidate and flagging it"
            )
            self.report.notes.append(
                f"reviewer cited SHA {short(verdict.reviewed_sha)} instead of {short(candidate)}"
            )
        log.info(f"review verdict: {verdict.verdict}", "code-reviewer")
        return verdict

    def _repair(self, contract: Contract, candidate: str, checks: list[CheckResult],
                verdict: Verdict, holdout_results: list | None = None) -> str:
        assert self.integration is not None
        log.phase("repair", f"cycle {self.cp.repair_cycle}")
        routed = route_findings(verdict, contract)
        # A withheld check tells the repair agent only that a behaviour is wrong.
        for finding in oat_holdouts.findings(holdout_results or []):
            owner = contract.owner_of(str(finding.get("file", ""))) or "backend-engineer"
            routed.setdefault(owner, []).append(finding)
        failing = [c for c in checks if not c.passed]
        if failing and not routed:
            routed = {"backend-engineer": [{"file": "(checks)", "problem": c.command, "required_fix": "make the check pass"}
                                          for c in failing]}

        repaired: list[Handoff] = []
        for role, findings in routed.items():
            task = next((t for t in contract.tasks if t.role == role), None)
            task_id = f"repair-{role}"
            worktree = self.manager.create(role, task_id, candidate)
            prompt = (
                f"Repair defects found during verification of issue #{contract.issue}. "
                f"You are starting from the verified candidate {candidate}.\n\n"
                "Defects assigned to you:\n"
                + "\n".join(
                    f"- {f.get('file', '?')}: {f.get('problem', '')} → {f.get('required_fix', '')}"
                    for f in findings
                )
                + ("\n\nFailing checks:\n" + "\n".join(f"- `{c.command}`: {c.output.splitlines()[-1] if c.output else 'failed'}"
                                                      for c in failing) if failing else "")
                + "\n\nFix only these defects. Do not weaken tests. Re-run the affected checks. "
                "Commit your work and finish with `done`, listing checks and any blocker."
            )
            result = self._run_agent(
                role, worktree.path, prompt, branch=worktree.branch, start_sha=candidate,
                allow_write=SPECS[role].allow_write, allow_bash=SPECS[role].allow_bash, tag=task_id,
            )
            if not is_clean(worktree.path):
                commit_all(worktree.path, f"agent({role}): repair after review")
            fake_task = task or contract.tasks[0]
            handoff = collect(worktree.path, _Renamed(fake_task, task_id), worktree.branch, candidate, result)
            if not handoff.commits:
                log.warn(f"{role} produced no repair commit", role)
                continue
            repaired.append(handoff)

        if not repaired:
            raise PipelineError("review requested changes but no repair commit was produced")

        integration = integrate(self.integration.path, repaired, [h.task_id for h in repaired])
        if not integration.clean:
            raise PipelineError("repair integration conflicted; run `oat run --resume` after resolving")
        self.handoffs.extend(repaired)
        save(self.handoffs, self.state.artifact(self.issue, "handoffs.json"))
        self.cp.integration = integration.to_dict()
        new_candidate = integration.sha
        log.info(f"repaired candidate {short(new_candidate)}")
        return new_candidate

    # ------------------------------------------------------------------ #
    # Phase 6: delivery
    # ------------------------------------------------------------------ #
    def phase_deliver(self) -> None:
        assert self.integration is not None
        contract = self.phase_contract()
        if self.cp.reached("delivered"):
            log.info("delivery already recorded")
            self.report.phase = "delivered"
            self.report.pr_url = str(self.cp.delivery.get("url", ""))
            self.report.body_path = str(self.cp.delivery.get("body_path", ""))
            return

        candidate = self.cp.candidate_sha or head_sha(self.integration.path)
        checks = self.cp.checks
        verdict = Verdict(
            verdict=str(self.cp.verdict.get("verdict", "")),
            summary=str(self.cp.verdict.get("summary", "")),
            reviewed_sha=str(self.cp.verdict.get("reviewed_sha", "")),
            findings=list(self.cp.verdict.get("findings", [])),
        )
        check_results = [
            CheckResult(c.get("command", ""), int(c.get("exit_code", 1)), c.get("output", ""))
            for c in checks
        ]
        problems = preflight(
            self.integration.path, candidate, check_results, verdict,
            all_passed(check_results) if check_results else True,
        )
        if problems:
            raise PipelineError("delivery preflight failed: " + "; ".join(problems))

        integrated = changed_files(self.integration.path, self.cp.base_sha)
        body = build_pr_body(
            contract,
            candidate=candidate,
            base=self.cp.base_branch,
            branch=self.branch,
            checks=check_results,
            verdict=verdict,
            handoffs=self.handoffs or self._load_handoffs(),
            integrated_files=integrated,
            repair_cycles=self.cp.repair_cycle,
            limitations=self.report.notes,
            holdouts=self.cp.holdouts,
        )
        body_path = self.root / ".git" / "agent-pr.md"
        body_path.write_text(body, encoding="utf-8")
        log.phase("deliver", f"PR body written to {body_path}")

        pushed = False
        if self.options.publish and not self.options.dry_run:
            pushed, detail = push_branch(self.integration.path, self.branch)
            if not pushed:
                raise PipelineError(f"could not push {self.branch}: {detail[:400]}")
            log.info(f"pushed {self.branch}")

        delivery = create_or_update_pr(
            self.integration.path,
            branch=self.branch,
            base=self.cp.base_branch,
            title=f"Implement issue #{self.issue}: {contract.title}",
            body_path=body_path,
            gh=self.gh,
            dry_run=not self.options.publish or self.options.dry_run,
        )
        delivery.pushed = pushed
        self.cp.advance("delivered", delivery=delivery.to_dict())
        self.cp.verdict["verdict"] = verdict.verdict
        self._save_state()

        self.report.phase = "delivered"
        self.report.pr_url = delivery.url
        self.report.body_path = str(body_path)
        self.report.errors.extend(delivery.errors)
        if delivery.errors:
            log.error("delivery issues: " + "; ".join(delivery.errors))
        elif delivery.skipped:
            self.report.notes.append("PR not opened (publishing disabled for this run)")

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _run_agent(self, role: str, workdir: Path, prompt: str, *, branch: str, start_sha: str,
                   allow_write: bool, allow_bash: bool, tag: str = "") -> AgentResult:
        spec = SPECS[role]
        ctx = ToolContext(
            root=workdir,
            role=role,
            allow_write=allow_write and spec.allow_write,
            allow_bash=allow_bash and spec.allow_bash,
            allow_publish=spec.allow_publish,
            bash_timeout_s=self.config.limits.bash_timeout_s,
        )
        transcript = self.state.transcript_dir(self.issue) / f"{role}-{tag or 'main'}-{int(time.time())}.json"
        agent = Agent(self.config, self.provider, ctx, role, self.budget, transcript_path=transcript)
        log.info(f"starting on {Path(workdir).name} ({self.config.role(role).resolved_model(self.config.provider)})", role)
        result = agent.run(prompt, branch=branch, start_sha=start_sha)
        if not result.ok:
            log.warn(f"ended without success: {result.error or result.summary[:160]}", role)
        return result

    def _issue_text(self) -> str:
        if self.config.project.issue_source == "file":
            path = self.root / "docs" / "work-items" / f"issue-{self.issue}.request.md"
            if not path.exists():
                raise PipelineError(f"issue source is 'file' but {path} does not exist")
            return path.read_text(encoding="utf-8")
        try:
            proc = subprocess.run(
                ["gh", "issue", "view", str(self.issue), "--json",
                 "number,title,body,labels,comments"],
                cwd=str(self.root), capture_output=True, text=True, timeout=120,
            )
        except FileNotFoundError as exc:
            raise PipelineError("gh CLI is not installed; use issue_source = \"file\" instead") from exc
        if proc.returncode != 0:
            raise PipelineError(f"could not read issue #{self.issue} with gh: {proc.stderr.strip()[:300]}")
        data = json.loads(proc.stdout or "{}")
        comments = "\n".join(
            f"- {c.get('author', {}).get('login', '?')}: {c.get('body', '')}" for c in data.get("comments", [])
        )
        labels = ", ".join(label.get("name", "") for label in data.get("labels", [])) or "none"
        return (
            f"Title: {data.get('title', '')}\n"
            f"Labels: {labels}\n\n"
            f"{data.get('body', '')}\n\n"
            f"Comments:\n{comments or '(none)'}\n"
        )


class _Renamed:
    """Task stand-in with a different id (repair runs are not contract tasks)."""

    def __init__(self, task, new_id: str) -> None:
        self._task = task
        self.id = new_id

    def __getattr__(self, item):
        return getattr(self._task, item)
