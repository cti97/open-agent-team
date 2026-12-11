"""Recovery on a fresh machine: state and the integration branch live on origin.

A lost runner must not lose the run. This clones the demo's origin into a new
directory and resumes there, with no local checkpoint and no worktrees.
"""

import subprocess

from oat.config import load_config
from oat.demo import run_demo
from oat.pipeline import Pipeline, RunOptions
from oat.providers import MockProvider


def test_resume_from_a_fresh_clone(tmp_path):
    report, base = run_demo(tmp_path / "first")
    assert report.phase == "delivered"

    clone = tmp_path / "fresh"
    subprocess.run(
        ["git", "clone", str(base / "origin.git"), str(clone)], check=True, capture_output=True
    )
    subprocess.run(["git", "checkout", "main"], cwd=clone, check=True, capture_output=True)

    # no local state and no worktrees, exactly like a brand-new runner
    assert not (clone / ".agent" / "state" / "issue-1" / "checkpoint.json").exists()
    (clone / ".agent").mkdir(exist_ok=True)
    (clone / ".agent" / "mock-script.json").write_text(
        (base / "repo" / ".agent" / "mock-script.json").read_text(), encoding="utf-8"
    )

    config = load_config(clone / "oat.toml", root=clone)
    pipeline = Pipeline(
        config,
        MockProvider.from_file(str(config.mock_script)),
        RunOptions(issue=1, yes=True, publish=False, resume=True, base="main"),
        gh=str(base / "bin" / "gh"),
    )
    recovered = pipeline.run()

    assert pipeline.cp.phase == "delivered"
    assert pipeline.cp.candidate_sha == report.candidate
    assert recovered.pr_url == report.pr_url or recovered.phase == "delivered"
