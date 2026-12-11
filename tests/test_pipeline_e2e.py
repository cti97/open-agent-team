"""End-to-end: a real repository, real worktrees, real commits, real checks, stub gh.

Only the model and the GitHub API are simulated. Everything the pipeline claims
to do on disk is asserted here.
"""

import json
import subprocess
import sys

import pytest

from oat.demo import run_demo
from oat.gitutils import head_sha, try_git


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    base = tmp_path_factory.mktemp("demo")
    report, path = run_demo(base)
    return report, path


def test_pipeline_reaches_delivery(demo):
    report, _ = demo
    assert report.phase == "delivered"
    assert report.errors == []
    assert report.verdict == "PASS"
    assert report.candidate and len(report.candidate) == 40


def test_integration_branch_contains_both_worker_commits(demo):
    report, base = demo
    repo = base / "repo"
    code, log, _ = try_git(repo, "log", "--oneline", "main..ai-team/issue-1")
    assert code == 0
    assert "backend-engineer" in log
    assert "test-engineer" in log
    assert head_sha(repo) == head_sha(repo)  # repository is usable
    # the candidate is the integration branch tip
    assert head_sha_of(repo, "ai-team/issue-1") == report.candidate


def head_sha_of(repo, ref):
    code, out, _ = try_git(repo, "rev-parse", ref)
    return out


def test_the_integrated_code_passes_its_tests(demo):
    _, base = demo
    integration = base / "repo" / ".agent" / "worktrees" / "issue-1" / "integration"
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=integration,
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "multiply" in (integration / "app" / "calc.py").read_text()


def test_pr_body_carries_evidence(demo):
    report, _ = demo
    body = open(report.body_path, encoding="utf-8").read()
    assert f"Closes #1" in body
    assert report.candidate in body
    assert "Verification evidence" in body
    assert "pytest" in body


def test_pushed_branch_exists_on_the_remote(demo):
    _, base = demo
    origin = base / "origin.git"
    proc = subprocess.run(["git", "rev-parse", "--verify", "ai-team/issue-1"],
                          cwd=origin, capture_output=True, text=True)
    assert proc.returncode == 0


def test_state_is_persisted_as_its_own_ref(demo):
    _, base = demo
    origin = base / "origin.git"
    proc = subprocess.run(["git", "for-each-ref", "refs/heads/ai-team/state"],
                          cwd=origin, capture_output=True, text=True)
    assert "ai-team/state/issue-1" in proc.stdout


def test_draft_pr_was_created_and_verified(demo):
    _, base = demo
    calls = json.loads((base / "bin" / "gh-calls.json").read_text())
    create = [c for c in calls if c[:2] == ["pr", "create"]]
    assert create and "--draft" in create[0]
    assert any(c[:2] == ["pr", "view"] for c in calls), "delivery must verify what GitHub received"


def test_checkpoint_records_the_run(demo):
    report, base = demo
    state = base / "repo" / ".agent" / "state" / "issue-1" / "checkpoint.json"
    data = json.loads(state.read_text())
    assert data["phase"] == "delivered"
    assert data["candidate_sha"] == report.candidate
    assert data["delivery"]["url"].startswith("https://github.com/")


def test_second_run_without_resume_is_refused(demo):
    _, base = demo
    from oat.config import load_config
    from oat.pipeline import Pipeline, PipelineError, RunOptions
    from oat.providers import MockProvider

    repo = base / "repo"
    config = load_config(repo / "oat.toml", root=repo)
    pipeline = Pipeline(
        config, MockProvider.from_file(str(config.mock_script)),
        RunOptions(issue=1, yes=True, publish=False), gh="gh",
    )
    with pytest.raises(PipelineError, match="--resume"):
        pipeline.run()
