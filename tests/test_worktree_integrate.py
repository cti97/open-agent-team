import subprocess

import pytest

from oat.contract import Task
from oat.gitutils import changed_files, commit_all, head_sha
from oat.handoff import Handoff, ownership_violations
from oat.integrate import integrate
from oat.worktree import WorktreeManager


def make_handoff(role, task_id, worktree, start_sha):
    return Handoff(
        role=role,
        task_id=task_id,
        branch=worktree.branch,
        worktree=str(worktree.path),
        start_sha=start_sha,
        head_sha=head_sha(worktree.path),
        commits=[head_sha(worktree.path)] if head_sha(worktree.path) != start_sha else [],
        changed_files=changed_files(worktree.path, start_sha),
    )


def test_worktrees_are_isolated_and_integrate_in_order(git_repo, run_git, tmp_path):
    manager = WorktreeManager(git_repo, tmp_path / "wt", "ai-team", 5)
    start = head_sha(git_repo)

    backend = manager.create("backend-engineer", "T1", start)
    frontend = manager.create("frontend-engineer", "T2", start)

    (backend.path / "calc.py").write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")
    commit_all(backend.path, "backend: multiply")
    (frontend.path / "ui.js").write_text("export const multiply = (a, b) => a * b;\n", encoding="utf-8")
    commit_all(frontend.path, "frontend: multiply button")

    # isolation: neither worktree sees the other's file
    assert not (backend.path / "ui.js").exists()
    assert not (frontend.path / "calc.py").exists()

    integration = manager.create_named("integration", "ai-team/issue-5", start)
    handoffs = [
        make_handoff("backend-engineer", "T1", backend, start),
        make_handoff("frontend-engineer", "T2", frontend, start),
    ]
    result = integrate(integration.path, handoffs, ["T1", "T2"])

    assert result.clean
    assert result.sha != start
    assert (integration.path / "calc.py").exists()
    assert (integration.path / "ui.js").exists()
    log = run_git("log", "--oneline", cwd=integration.path)
    assert log.count("\n") == 2  # two commits on top of the baseline


def test_integration_conflict_is_aborted_not_guessed(git_repo, run_git, tmp_path):
    manager = WorktreeManager(git_repo, tmp_path / "wt", "ai-team", 6)
    start = head_sha(git_repo)

    first = manager.create("backend-engineer", "T1", start)
    (first.path / "shared.txt").write_text("from backend\n", encoding="utf-8")
    commit_all(first.path, "backend: shared file")

    second = manager.create("frontend-engineer", "T2", start)
    (second.path / "shared.txt").write_text("from frontend\n", encoding="utf-8")
    commit_all(second.path, "frontend: shared file")

    integration = manager.create_named("integration", "ai-team/issue-6", start)
    handoffs = [
        make_handoff("backend-engineer", "T1", first, start),
        make_handoff("frontend-engineer", "T2", second, start),
    ]
    result = integrate(integration.path, handoffs, ["T1", "T2"])

    assert not result.clean
    assert result.conflicts and "did not apply cleanly" in result.conflicts[0]
    # the conflicted cherry-pick was aborted: the tree is clean and only T1 landed
    assert run_git("status", "--porcelain", cwd=integration.path) == ""
    assert (integration.path / "shared.txt").read_text() == "from backend\n"
    assert not (integration.path / ".git" / "CHERRY_PICK_HEAD").exists()


def test_ownership_violations_are_detected():
    handoff = Handoff(
        role="backend-engineer",
        task_id="T1",
        branch="b",
        worktree="/tmp/x",
        start_sha="a",
        head_sha="b",
        changed_files=["app/calc.py", "secrets.env"],
    )
    assert ownership_violations(handoff, ["app/calc.py"]) == ["secrets.env"]


def test_worktree_paths_are_unique_per_task(git_repo, tmp_path):
    manager = WorktreeManager(git_repo, tmp_path / "wt", "ai-team", 8)
    start = head_sha(git_repo)
    a = manager.create("backend-engineer", "T1", start)
    b = manager.create("backend-engineer", "T2", start)
    assert a.path != b.path
    assert a.branch != b.branch
    assert a.branch == "ai-team/8/backend-engineer/T1"


def test_remove_all_cleans_worktrees(git_repo, tmp_path):
    manager = WorktreeManager(git_repo, tmp_path / "wt", "ai-team", 9)
    start = head_sha(git_repo)
    manager.create("backend-engineer", "T1", start)
    assert (tmp_path / "wt" / "issue-9" / "backend-engineer-T1").exists()
    assert manager.remove_all(9) == 1
    assert not (tmp_path / "wt" / "issue-9" / "backend-engineer-T1").exists()


def test_concurrent_worktree_creation_is_serialised(git_repo, tmp_path, monkeypatch):
    import threading
    import time

    import oat.worktree as worktree_mod

    manager = WorktreeManager(git_repo, tmp_path / "wt", "ai-team", 10)
    start = head_sha(git_repo)
    real_git = worktree_mod.git
    guard = threading.Lock()
    active = 0
    max_active = 0

    def slow_git(cwd, *args, **kwargs):
        nonlocal active, max_active
        if args[:2] == ("worktree", "add"):
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            try:
                return real_git(cwd, *args, **kwargs)
            finally:
                with guard:
                    active -= 1
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(worktree_mod, "git", slow_git)
    errors = []

    def create(task_id):
        try:
            manager.create("backend-engineer", task_id, start)
        except Exception as exc:  # pragma: no cover - only hit on regression
            errors.append(exc)

    threads = [threading.Thread(target=create, args=(f"T{i}",)) for i in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert max_active == 1
