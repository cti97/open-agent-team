"""Command line entry point: `oat <command>`."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

from . import __version__, log
from .config import CONFIG_FILENAME, DEFAULT_CONFIG, ConfigError, load_config
from .contract import contract_path, parse, set_approved
from .demo import run_demo
from .pipeline import ApprovalRequired, Pipeline, PipelineError, RunOptions
from .providers import OpenAICompatProvider, ProviderError, build_provider
from .state import StateStore

REPO_ROOT_HINT = "run this from the root of the repository you want the team to work on"


def _config(path: str | None, root: Path | None = None):
    return load_config(path, root=root)


def _capabilities(args) -> set[str] | None:
    """The worker's declared capabilities: `--capability` first, then OAT_CAPABILITIES.

    `None` means "not declared" — a human or a tool looking at the queue may take anything.
    An explicitly empty declaration (`--capability ""` or OAT_CAPABILITIES="") is a worker
    with no capabilities, which is not the same thing and must only take unlabelled work.
    """
    values = list(getattr(args, "capability", None) or [])
    declared = bool(values) or "OAT_CAPABILITIES" in os.environ
    if not values:
        values = [part for part in re.split(r"[,\s]+", os.environ.get("OAT_CAPABILITIES", "")) if part]
    if not declared:
        return None
    return {value.strip().lower() for value in values if value.strip()}


def _integration_worktree(root: Path, issue: int, cfg) -> Path:
    return root / cfg.project.worktree_dir / f"issue-{issue}" / "integration"


def _contract_file(root: Path, issue: int, cfg) -> Path | None:
    """The contract lives in the integration worktree once a run exists."""
    worktree_file = _integration_worktree(root, issue, cfg) / contract_path(Path("."), issue)
    if worktree_file.exists():
        return worktree_file
    main_file = contract_path(root, issue)
    return main_file if main_file.exists() else None


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #


def cmd_init(args) -> int:
    root = Path.cwd()
    target = root / CONFIG_FILENAME
    if target.exists() and not args.force:
        print(f"{target} already exists (use --force to overwrite)")
    else:
        target.write_text(DEFAULT_CONFIG, encoding="utf-8")
        print(f"wrote {target}")
    ignore = root / ".gitignore"
    lines = set(ignore.read_text(encoding="utf-8").splitlines()) if ignore.exists() else set()
    if ".agent/" not in lines:
        existing = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
        ignore.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n") + ".agent/\n",
                          encoding="utf-8")
    print(
        "\nNext:\n"
        "  1. set [provider] base_url and model to your open-weight endpoint\n"
        "  2. set [project.checks] to the commands this repository must pass\n"
        "  3. oat doctor\n"
        "  4. oat contract --issue <n>   then review and `oat approve --issue <n>`\n"
        "  5. oat run --issue <n>\n"
    )
    return 0


def cmd_doctor(args) -> int:
    cfg = _config(args.config)
    ok = True

    def line(status: str, name: str, detail: str = "") -> None:
        print(f"[{status:<4}] {name:<22} {detail}")

    print(f"open-agent-team {__version__}  (python {sys.version.split()[0]})")
    if not (cfg.root / ".git").exists():
        line("FAIL", "git repository", f"{cfg.root} is not a git repo")
        ok = False
    else:
        line("ok", "git repository", str(cfg.root))
    if shutil.which("gh"):
        line("ok", "gh CLI", shutil.which("gh") or "")
    else:
        line("warn", "gh CLI", "missing: draft PRs cannot be opened (use --no-publish)")
    if cfg.mock_script:
        line("ok", "provider", f"mock script {cfg.mock_script}")
        return 0 if ok else 1

    provider = OpenAICompatProvider(cfg.provider, retries=1)
    line("info", "endpoint", cfg.provider.endpoint())
    try:
        models = provider.list_models()
        line("ok", "endpoint reachable", f"{len(models)} model(s) advertised")
    except Exception as exc:  # noqa: BLE001 - doctor reports, never raises
        line("FAIL", "endpoint reachable", str(exc)[:160])
        return 1

    model = cfg.provider.model
    # Ollama cloud models are resolved on demand and never appear in /v1/models,
    # so a missing list entry is not evidence that the model is unavailable.
    hosted = model.endswith(":cloud") or model.endswith("-cloud")
    listed = model in models or any(m.split(":")[0] == model.split(":")[0] for m in models)
    if hosted:
        line("ok", "configured model", f"{model} (hosted through the local daemon)")
    elif models and not listed:
        line("warn", "configured model", f"'{model}' is not in the endpoint's list")
    else:
        line("ok", "configured model", model)

    # Probe tool calling: one tiny request that must produce a tool call.
    probe_tools = [{
        "type": "function",
        "function": {
            "name": "report_ready",
            "description": "Confirm the model can call tools.",
            "parameters": {"type": "object", "properties": {"ready": {"type": "boolean"}},
                           "required": ["ready"]},
        },
    }]
    try:
        response = provider.chat(
            [{"role": "user", "content": "Call report_ready with ready=true. Do not answer in prose."}],
            tools=probe_tools,
            model=model,
            temperature=0.0,
        )
        if response.tool_calls:
            line("ok", "tool calling", f"native ({response.tool_calls[0].name})")
        else:
            line("warn", "tool calling", "no tool call returned; set tool_mode = \"json\"")
    except ProviderError as exc:
        line("warn", "tool calling", str(exc)[:160])

    checks = cfg.all_checks()
    line("info", "checks configured", f"{len(checks)}: {', '.join(checks) or '(none)'}")
    if not checks:
        line("warn", "checks", "no [project.checks] entries; verification would rest on review alone")
    return 0 if ok else 1


def cmd_contract(args) -> int:
    cfg = _config(args.config)
    opts = RunOptions(issue=args.issue, base=args.base, yes=False, contract_only=True)
    pipeline = Pipeline(cfg, build_provider(cfg), opts, gh=args.gh)
    try:
        pipeline.run()
    except ApprovalRequired:
        pass
    except PipelineError as exc:
        log.error(str(exc))
        return exc.exit_code
    path = _contract_file(cfg.root, args.issue, cfg)
    if path:
        print(f"\ncontract: {path}\n\nReview it, then run: oat approve --issue {args.issue}")
    return 0


def cmd_approve(args) -> int:
    cfg = _config(args.config)
    path = _contract_file(cfg.root, args.issue, cfg)
    if not path:
        log.error(f"no contract for issue #{args.issue}; run `oat contract --issue {args.issue}` first")
        return 1
    contract = set_approved(path, not args.revoke)
    print(f"approved={str(contract.approved).lower()}  {path}")
    state_path = cfg.root / cfg.project.state_dir / f"issue-{args.issue}" / "checkpoint.json"
    if state_path.exists():
        from .state import Checkpoint, StateStore

        store = StateStore(cfg.root / cfg.project.state_dir)
        checkpoint = store.load(args.issue)
        if checkpoint and checkpoint.phase in ("contract", "approved") and checkpoint.phase != (
            "approved" if contract.approved else "contract"
        ):
            checkpoint.advance("approved" if contract.approved else "contract",
                               approved=contract.approved)
            store.save(checkpoint)
            print(f"checkpoint moved to '{checkpoint.phase}'")
    worktree = _integration_worktree(cfg.root, args.issue, cfg)
    if worktree.exists():
        from .gitutils import commit_all

        sha = commit_all(worktree, f"contract: {'approve' if contract.approved else 'revoke'} issue #{args.issue}")
        print(f"committed in {worktree.name}: {sha[:7] if sha else '(nothing to commit)'}")
    else:
        print("no integration worktree yet; the file will be committed when the run starts")
    return 0


def cmd_run(args) -> int:
    cfg = _config(args.config)
    if args.next and args.issue is not None:
        log.error("use either --issue or --next, not both")
        return 1
    if not args.next and args.issue is None:
        log.error("pass --issue N, or --next to take the next ready issue from the queue")
        return 1

    claimed: int | None = None
    capabilities = _capabilities(args)
    if args.next:
        from . import queue as oat_queue

        item = oat_queue.next_issue(cfg, capabilities)
        if item is None:
            print(oat_queue.render(oat_queue.inspect(cfg, capabilities), cfg.queue.max_attempts))
            return 1
        owner = args.owner or oat_queue.default_owner()
        ok, detail = oat_queue.claim(
            cfg.root, item.issue, cfg.project.branch_prefix,
            owner=owner, ttl_minutes=cfg.queue.claim_ttl_minutes, note="oat run --next",
        )
        if not ok:
            log.error(detail)
            return 1
        claimed = item.issue
        args.issue = item.issue
        print(f"claimed issue #{item.issue} as {owner}")

    code = _execute_run(cfg, args)

    if claimed is not None:
        _after_claim(cfg, claimed, code, args.owner)
    return code


def _after_claim(cfg, issue: int, code: int, owner: str | None) -> None:
    """Settle a claim after a run: release on success, count real failures only.

    Exit code 2 means "the contract is not approved" and 130 means "a human pressed
    Ctrl-C". Neither is the issue's fault, so neither spends an attempt.
    """
    from . import queue as oat_queue

    if code in (0, 2, 130):
        oat_queue.release(cfg.root, issue, cfg.project.branch_prefix, owner=owner)
        if code == 2:
            print(f"released issue #{issue}: it is waiting for a human to approve the contract")
        return

    counters = oat_queue.bump_attempts(
        cfg.root, issue, cfg.project.branch_prefix,
        error=f"run exited {code}", max_attempts=cfg.queue.max_attempts,
    )
    oat_queue.release(cfg.root, issue, cfg.project.branch_prefix, force=True)
    if counters.escalated:
        oat_queue.label_issue(cfg, issue, cfg.queue.escalated_label)
        path = oat_queue.escalate_local(
            cfg, issue, f"{counters.attempts} failed attempt(s); last error: {counters.last_error}"
        )
        log.error(
            f"issue #{issue} escalated after {counters.attempts} failed attempt(s); "
            f"a human must look. Marker: {path}"
        )


def _execute_run(cfg, args) -> int:
    state_path = cfg.root / cfg.project.state_dir / f"issue-{args.issue}" / "checkpoint.json"
    opts = RunOptions(
        issue=args.issue,
        base=args.base,
        yes=args.yes,
        # --next means "run whatever is queued": a contract that was approved but never
        # built resumes from its checkpoint, while a fresh issue starts cleanly.
        resume=args.resume or (args.next and state_path.exists()),
        publish=not args.no_publish,
        dry_run=args.dry_run,
        max_repairs=args.max_repairs,
    )
    pipeline = Pipeline(cfg, build_provider(cfg), opts, gh=args.gh)
    try:
        report = pipeline.run()
    except ApprovalRequired as exc:
        print(f"\n{exc}\n")
        return exc.exit_code
    except PipelineError as exc:
        log.error(str(exc))
        try:
            pipeline.state.artifact(args.issue, "report.md").write_text(
                pipeline.report.markdown(), encoding="utf-8"
            )
        except OSError:
            pass
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover
        log.warn("interrupted; rerun with --resume")
        return 130

    artifact = pipeline.state.artifact(args.issue, "report.md")
    artifact.write_text(report.markdown(), encoding="utf-8")
    pipeline.state.artifact(args.issue, "report.json").write_text(
        json.dumps(report.to_dict(), indent=2), encoding="utf-8"
    )
    print("\n" + report.markdown())
    print(f"report: {artifact}")
    return 0


def cmd_status(args) -> int:
    cfg = _config(args.config)
    store = StateStore(cfg.root / cfg.project.state_dir)
    checkpoint = store.load(args.issue)
    if not checkpoint:
        print(f"no state for issue #{args.issue}")
        return 1
    print(json.dumps(checkpoint.to_dict(), indent=2))
    return 0


def cmd_holdouts(args) -> int:
    """Show the hidden acceptance checks — for the human, never for a worker."""
    cfg = _config(args.config)
    from . import holdouts as oat_holdouts

    holdouts = oat_holdouts.load(cfg.root, args.issue)
    source = oat_holdouts.path(cfg.root, args.issue)
    if not holdouts:
        holdouts = oat_holdouts.fetch(cfg.root, args.issue, cfg.project.branch_prefix)
        source = oat_holdouts.ref(cfg.project.branch_prefix, args.issue)
    if not holdouts:
        print(f"no holdout checks recorded for issue #{args.issue}")
        return 1
    if args.json:
        print(json.dumps([holdout.to_dict() for holdout in holdouts], indent=2))
        return 0
    print(oat_holdouts.render_human(holdouts))
    print(f"\nsource: {source}")
    return 0


def cmd_queue(args) -> int:
    cfg = _config(args.config)
    from . import queue as oat_queue

    capabilities = _capabilities(args)
    items = oat_queue.inspect(cfg, capabilities)
    if args.json:
        print(json.dumps([{
            "issue": item.issue,
            "state": item.state,
            "title": item.title,
            "detail": item.detail,
            "owner": item.claim.owner if item.claim else "",
            "attempts": item.counters.attempts if item.counters else 0,
            "priority": item.priority,
            "priority_label": item.priority_label,
            "requires": item.requires,
            "depends_on": item.depends_on,
        } for item in items], indent=2))
        return 0
    print(oat_queue.render(items, cfg.queue.max_attempts))
    return 0


def cmd_split(args) -> int:
    cfg = _config(args.config)
    from .split import SplitError, create, plan, read_parent, render_created, render_plan

    try:
        parent = read_parent(cfg, args.issue, gh=args.gh)
        planned = plan(cfg, build_provider(cfg), parent)
    except SplitError as exc:
        log.error(str(exc))
        return 1

    if not args.create:
        print(render_plan(planned))
        print("\nNothing filed. Re-run with --create to file these issues.")
        return 0

    if planned.open_questions and not args.force:
        print(render_plan(planned))
        log.error(
            "the planner has open questions; resolve them in the intent, or pass --force "
            "to file the plan as it stands"
        )
        return 1

    try:
        _, problems = create(cfg, planned, gh=args.gh)
    except SplitError as exc:
        log.error(str(exc))
        return 1
    print(render_created(planned, problems))
    return 1 if problems else 0


def cmd_claim(args) -> int:
    cfg = _config(args.config)
    from . import queue as oat_queue

    owner = args.owner or oat_queue.default_owner()
    if args.break_stale:
        ok, detail = oat_queue.release(cfg.root, args.issue, cfg.project.branch_prefix, force=True)
        if not ok:
            log.error(detail)
            return 1
    ok, detail = oat_queue.claim(
        cfg.root, args.issue, cfg.project.branch_prefix, owner=owner,
        ttl_minutes=args.ttl or cfg.queue.claim_ttl_minutes, note="manual claim",
    )
    if not ok:
        log.error(detail)
        return 1
    print(f"claimed issue #{args.issue} as {detail}")
    return 0


def cmd_release(args) -> int:
    cfg = _config(args.config)
    from . import queue as oat_queue

    ok, detail = oat_queue.release(
        cfg.root, args.issue, cfg.project.branch_prefix, owner=args.owner, force=args.force
    )
    if not ok:
        log.error(detail)
        return 1
    print(f"released issue #{args.issue}: {detail}")
    if args.reset:
        oat_queue.reset_counters(cfg.root, args.issue, cfg.project.branch_prefix)
        print(f"reset the attempt counter for issue #{args.issue}")
    return 0


def cmd_feedback(args) -> int:
    cfg = _config(args.config)
    from . import feedback as oat_feedback

    items, problems = oat_feedback.collect(cfg, args.issue, pr=args.pr or "", gh=args.gh)
    if not items:
        print(oat_feedback.render(items, problems))
        return 0
    if args.dry_run:
        print("dry run: would file")
        print(oat_feedback.render(items, problems))
        return 0

    filed = 0
    for item in items:
        ok, destination = oat_feedback.file_feedback(cfg, args.issue, item, gh=args.gh)
        status = "filed" if ok else "skipped"
        print(f"{status}: {item.title} -> {destination}")
        filed += 1 if ok else 0
    for problem in problems:
        print(f"note: {problem}")
    print(f"\n{filed} new issue(s) for the queue; `oat queue` to see them")
    return 0


def cmd_node(args) -> int:
    """Run one item handed over by the night shift manager (nsm harness protocol)."""
    from . import node as oat_node

    try:
        invocation = oat_node.read_invocation(brief=_read_brief(args.brief))
        cfg = oat_node.load(args.repo, args.config)
        issue = args.issue or oat_node.issue_from(invocation.title, invocation.brief)
        if issue is None:
            raise oat_node.NodeError(
                "the item does not name an issue: put the number in the title (`#123 …`) or the "
                "brief (`issue #123`), or pass --issue N."
            )
        print(oat_node.summary(invocation, issue))
        created = oat_node.ensure_request(cfg, issue, invocation)
        if created is not None:
            print(f"wrote the item's brief as {created.relative_to(cfg.root)}")
    except oat_node.NodeError as exc:
        log.error(str(exc))
        return 1

    try:
        return oat_node.run(
            cfg, invocation, provider=build_provider(cfg), issue=issue, base=args.base,
            yes=args.yes, publish=not args.no_publish, dry_run=args.dry_run, gh=args.gh,
            approve_on_retry=args.approve_on_retry,
        )
    except oat_node.NodeError as exc:
        log.error(str(exc))
        return 1


def _read_brief(path: str | None) -> str | None:
    if not path:
        return None
    return Path(path).read_text(encoding="utf-8")


def cmd_clean(args) -> int:
    cfg = _config(args.config)
    from .worktree import WorktreeManager

    manager = WorktreeManager(cfg.root, cfg.root / cfg.project.worktree_dir,
                              cfg.project.branch_prefix, args.issue)
    if not args.yes:
        print(f"would remove worktrees under {manager.base_dir / f'issue-{args.issue}'}")
        print("re-run with --yes to remove them, or --state too to delete checkpoints")
        return 0
    removed = manager.remove_all(args.issue)
    print(f"removed {removed} worktree(s)")
    if args.state:
        state_dir = cfg.root / cfg.project.state_dir / f"issue-{args.issue}"
        if state_dir.exists():
            shutil.rmtree(state_dir)
            print(f"removed {state_dir}")
    print(f"the branch {cfg.project.branch_prefix}/issue-{args.issue} was left intact")
    return 0


def cmd_demo(args) -> int:
    try:
        report, base = run_demo(args.dir)
    except PipelineError as exc:
        log.error(str(exc))
        return exc.exit_code
    print("\n" + report.markdown())
    print(f"demo repository: {base}")
    if report.errors:
        return 1
    if report.phase != "delivered":
        return 1
    pr_body = Path(report.body_path)
    if not pr_body.exists() or "Verification evidence" not in pr_body.read_text(encoding="utf-8"):
        print("PR body is missing verification evidence")
        return 1
    return 0


def cmd_models(args) -> int:
    cfg = _config(args.config)
    provider = OpenAICompatProvider(cfg.provider, retries=1)
    try:
        for model in provider.list_models():
            print(model)
    except Exception as exc:  # noqa: BLE001
        log.error(f"could not list models: {exc}")
        return 1
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oat",
        description="Six-role AI engineering team for GitHub issues, running on open-weight models.",
    )
    parser.add_argument("--version", action="version", version=f"open-agent-team {__version__}")
    parser.add_argument("--config", help=f"path to {CONFIG_FILENAME}")
    parser.add_argument("--quiet", action="store_true", help="suppress progress logging")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="write oat.toml and .gitignore entries")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init)

    doctor = sub.add_parser("doctor", help="check git, gh, the endpoint and tool calling")
    doctor.set_defaults(func=cmd_doctor)

    contract = sub.add_parser("contract", help="have the Architect draft the work contract")
    contract.add_argument("--issue", type=int, required=True)
    contract.add_argument("--base")
    contract.add_argument("--gh", default="gh")
    contract.set_defaults(func=cmd_contract)

    approve = sub.add_parser("approve", help="approve (or revoke) the contract for an issue")
    approve.add_argument("--issue", type=int, required=True)
    approve.add_argument("--revoke", action="store_true")
    approve.set_defaults(func=cmd_approve)

    run = sub.add_parser("run", help="run the full pipeline for one issue")
    run.add_argument("--issue", type=int)
    run.add_argument("--next", action="store_true",
                     help="claim the next ready issue from the queue and run it")
    run.add_argument("--owner", help="claim owner identity (default: host:pid or $OAT_OWNER)")
    run.add_argument("--capability", action="append", metavar="NAME",
                     help="declare a worker capability; repeatable, or set OAT_CAPABILITIES")
    run.add_argument("--base", help="base branch (default: [project].base_branch)")
    run.add_argument("--yes", action="store_true", help="auto-approve the contract")
    run.add_argument("--resume", action="store_true", help="continue an interrupted run")
    run.add_argument("--no-publish", action="store_true", help="stop before pushing or opening a PR")
    run.add_argument("--dry-run", action="store_true", help="write the PR body but do not push")
    run.add_argument("--max-repairs", type=int, help="override [limits].max_repair_cycles")
    run.add_argument("--gh", default="gh")
    run.set_defaults(func=cmd_run)

    listing = sub.add_parser("queue", help="show the issue queue and why each issue is or is not runnable")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--capability", action="append", metavar="NAME",
                         help="show what this worker could take (repeatable, or OAT_CAPABILITIES)")
    listing.set_defaults(func=cmd_queue)

    take = sub.add_parser("claim", help="claim an issue so no other worker picks it up")
    take.add_argument("--issue", type=int, required=True)
    take.add_argument("--owner")
    take.add_argument("--ttl", type=int, help="claim lifetime in minutes")
    take.add_argument("--break-stale", action="store_true", help="force-release an existing claim first")
    take.set_defaults(func=cmd_claim)

    drop = sub.add_parser("release", help="release a claim")
    drop.add_argument("--issue", type=int, required=True)
    drop.add_argument("--owner")
    drop.add_argument("--force", action="store_true", help="release a claim held by someone else")
    drop.add_argument("--reset", action="store_true", help="also reset the attempt counter")
    drop.set_defaults(func=cmd_release)

    fb = sub.add_parser("feedback", help="file the run's limitations as issues for the queue")
    fb.add_argument("--issue", type=int, required=True)
    fb.add_argument("--pr", help="also read post-merge check results from this PR")
    fb.add_argument("--dry-run", action="store_true")
    fb.add_argument("--gh", default="gh")
    fb.set_defaults(func=cmd_feedback)

    spl = sub.add_parser("split", help="split a release intent into linked, dependency-ordered issues")
    spl.add_argument("--issue", type=int, required=True)
    spl.add_argument("--create", action="store_true",
                     help="file the issues; without it the plan is printed and nothing is created")
    spl.add_argument("--force", action="store_true",
                     help="file even when the planner recorded open questions")
    spl.add_argument("--gh", default="gh")
    spl.set_defaults(func=cmd_split)

    node = sub.add_parser(
        "node", help="run one item handed over by the night shift manager (harness protocol)"
    )
    node.add_argument("--repo", help="checkout to work on (default: $OAT_REPO or the cwd)")
    node.add_argument("--issue", type=int, help="issue number (default: read from the item's title or brief)")
    node.add_argument("--brief", help="read the brief from this file instead of $NSM_BRIEF_FILE")
    node.add_argument("--base", help="base branch (default: [project].base_branch)")
    node.add_argument("--yes", action="store_true", help="auto-approve the contract")
    node.add_argument(
        "--approve-on-retry", action="store_true",
        help="fallback for a board that does not send NSM_APPROVED_ACTION: treat attempt > 1 "
             "as the operator's approval (a requeue can be a grant or a lost lease, so this "
             "is opt-in)",
    )
    node.add_argument("--no-publish", action="store_true")
    node.add_argument("--dry-run", action="store_true")
    node.add_argument("--gh", default="gh")
    node.set_defaults(func=cmd_node)

    status = sub.add_parser("status", help="print the checkpoint for an issue")
    status.add_argument("--issue", type=int, required=True)
    status.set_defaults(func=cmd_status)

    hidden = sub.add_parser("holdouts", help="show the hidden acceptance checks for an issue")
    hidden.add_argument("--issue", type=int, required=True)
    hidden.add_argument("--json", action="store_true")
    hidden.set_defaults(func=cmd_holdouts)

    clean = sub.add_parser("clean", help="remove agent worktrees")
    clean.add_argument("--issue", type=int, required=True)
    clean.add_argument("--yes", action="store_true")
    clean.add_argument("--state", action="store_true", help="also delete checkpoints and transcripts")
    clean.set_defaults(func=cmd_clean)

    demo = sub.add_parser("demo", help="run the whole pipeline with a scripted model")
    demo.add_argument("--dir", help="where to build the demo repository")
    demo.set_defaults(func=cmd_demo)

    models = sub.add_parser("models", help="list models from the configured endpoint")
    models.set_defaults(func=cmd_models)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    log.set_quiet(args.quiet)
    if args.command not in ("init", "demo", "node"):
        # `node` reads oat.toml from --repo, not from the cwd: the board starts a harness
        # in an empty per-run directory. It validates its own config.
        try:
            _config(args.config)
        except ConfigError as exc:
            log.error(str(exc))
            return 1
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        log.error(str(exc))
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
