"""Repair cycle: a CHANGES_REQUESTED verdict routes defects back to the owning role,
and the new candidate is re-tested and re-reviewed from scratch.
"""

import json

from oat.config import load_config
from oat.demo import (
    CALC_FIXED,
    MOCK_SCRIPT,
    TEST_FIXED,
    build_demo_repo,
    make_origin,
    write_gh_stub,
)
from oat.gitutils import head_sha, try_git
from oat.pipeline import Pipeline, RunOptions
from oat.providers import MockProvider

REPAIRED_CALC = CALC_FIXED.replace(
    'raise TypeError("multiply() accepts numbers only")',
    'raise TypeError("multiply() accepts numbers only (got non-numeric input)")',
)

VERIFY_TURN = {
    "tool_calls": [
        {"name": "bash", "args": {"command": "python -m pytest -q"}},
        {"name": "done", "args": {"summary": "acceptance criteria hold"}},
    ]
}


def test_review_failure_triggers_routed_repair(tmp_path):
    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    stub = write_gh_stub(tmp_path / "bin")

    script = json.loads(json.dumps(MOCK_SCRIPT))  # deep copy
    script["backend-engineer"] = script["backend-engineer"] + [
        {
            "tool_calls": [
                {"name": "read_file", "args": {"path": "app/calc.py"}},
                {"name": "write_file", "args": {"path": "app/calc.py", "content": REPAIRED_CALC}},
                {"name": "bash", "args": {"command": "python -m pytest -q"}},
                {"name": "done", "args": {"summary": "named the rejected type in the TypeError"}},
            ]
        }
    ]
    script["test-engineer"] = script["test-engineer"] + [VERIFY_TURN]
    script["code-reviewer"] = [
        {
            "tool_calls": [
                {
                    "name": "submit_verdict",
                    "args": {
                        "verdict": "CHANGES_REQUESTED",
                        "summary": "the rejection message is too vague for callers",
                        "findings": [
                            {
                                "file": "app/calc.py",
                                "problem": "TypeError message does not say what was rejected",
                                "consequence": "callers cannot debug bad input",
                                "required_fix": "name the offending type in the message",
                            }
                        ],
                    },
                }
            ]
        },
        {
            "tool_calls": [
                {"name": "submit_verdict", "args": {"verdict": "PASS", "summary": "message is clear now"}}
            ]
        },
    ]
    (repo / ".agent" / "mock-script.json").write_text(json.dumps(script), encoding="utf-8")

    config = load_config(repo / "oat.toml", root=repo)
    pipeline = Pipeline(
        config,
        MockProvider.from_file(str(config.mock_script)),
        RunOptions(issue=1, yes=True, publish=True, base="main"),
        gh=str(stub),
    )
    report = pipeline.run()

    assert report.phase == "delivered"
    assert report.verdict == "PASS"
    assert pipeline.cp.repair_cycle == 1
    assert any("verification failed" in note for note in report.notes), report.notes

    integration = repo / ".agent" / "worktrees" / "issue-1" / "integration"
    _, log, _ = try_git(integration, "log", "--oneline")
    assert "repair after review" in log
    assert head_sha(integration) == pipeline.cp.candidate_sha
    assert "got non-numeric input" in (integration / "app" / "calc.py").read_text()

    body = (repo / ".git" / "agent-pr.md").read_text()
    assert "1 repair cycle(s)" in body
    assert pipeline.cp.candidate_sha in body
