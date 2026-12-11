"""The contract validator's retry path: a bad plan gets one corrected attempt."""

import json

import pytest

from oat.config import load_config
from oat.demo import build_demo_repo, make_origin, write_gh_stub, MOCK_SCRIPT, CALC_FIXED, TEST_FIXED
from oat.pipeline import Pipeline, RunOptions
from oat.providers import MockProvider

BAD_PLAN = {
    "title": "Add multiply",
    "acceptance_criteria": ["multiply works"],
    "tasks": [
        {"id": "T1", "role": "backend-engineer", "title": "impl", "brief": "add it"}  # no files!
    ],
}

GOOD_PLAN = {
    "issue": 1,
    "title": "Add multiply",
    "summary": "Add a validated multiply().",
    "acceptance_criteria": ["multiply works", "bad input raises"],
    "tasks": [
        {
            "id": "T1",
            "role": "backend-engineer",
            "title": "Implement multiply",
            "brief": "Add multiply to app/calc.py",
            "files": ["app/calc.py"],
            "depends_on": [],
            "checks": ["python -m pytest -q"],
        },
        {
            "id": "T2",
            "role": "test-engineer",
            "title": "Cover multiply",
            "brief": "Add tests",
            "files": ["tests/test_calc.py"],
            "depends_on": [],
            "checks": ["python -m pytest -q"],
        },
    ],
}


def build(tmp_path):
    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    script = {
        "architect": [
            {"tool_calls": [{"name": "submit_plan", "args": BAD_PLAN}]},
            {"tool_calls": [{"name": "submit_plan", "args": GOOD_PLAN}]},
        ],
        "backend-engineer": [
            {"tool_calls": [
                {"name": "write_file", "args": {"path": "app/calc.py", "content": CALC_FIXED}},
                {"name": "done", "args": {"summary": "implemented multiply"}},
            ]}
        ],
        "test-engineer": [
            {"tool_calls": [
                {"name": "write_file", "args": {"path": "tests/test_calc.py", "content": TEST_FIXED}},
                {"name": "done", "args": {"summary": "added tests"}},
            ]},
            {"tool_calls": [
                {"name": "bash", "args": {"command": "python -m pytest -q"}},
                {"name": "done", "args": {"summary": "criteria hold"}},
            ]},
        ],
        "code-reviewer": [
            {"tool_calls": [{"name": "submit_verdict", "args": {"verdict": "PASS", "summary": "ok"}}]}
        ],
    }
    (repo / ".agent" / "mock-script.json").write_text(json.dumps(script, indent=2), encoding="utf-8")
    return repo, write_gh_stub(tmp_path / "bin")


def test_bad_contract_is_retried_with_feedback(tmp_path):
    repo, stub = build(tmp_path)
    config = load_config(repo / "oat.toml", root=repo)
    provider = MockProvider.from_file(str(config.mock_script))
    pipeline = Pipeline(
        config, provider, RunOptions(issue=1, yes=True, publish=True, base="main"), gh=str(stub)
    )
    report = pipeline.run()

    assert report.phase == "delivered"
    contract = (repo / "docs" / "work-items" / "issue-1.md")
    text = (repo / ".agent" / "worktrees" / "issue-1" / "integration" / "docs" / "work-items" / "issue-1.md").read_text()
    assert '"files": [\n        "app/calc.py"' in text
    assert provider.calls  # the architect ran twice


def test_invalid_twice_fails_loudly(tmp_path):
    repo, stub = build(tmp_path)
    script = json.loads((repo / ".agent" / "mock-script.json").read_text())
    script["architect"] = [
        {"tool_calls": [{"name": "submit_plan", "args": BAD_PLAN}]},
        {"tool_calls": [{"name": "submit_plan", "args": BAD_PLAN}]},
    ]
    (repo / ".agent" / "mock-script.json").write_text(json.dumps(script), encoding="utf-8")

    config = load_config(repo / "oat.toml", root=repo)
    pipeline = Pipeline(
        config,
        MockProvider.from_file(str(config.mock_script)),
        RunOptions(issue=1, yes=True, publish=False, base="main"),
        gh=str(stub),
    )
    from oat.pipeline import PipelineError

    with pytest.raises(PipelineError, match="still invalid"):
        pipeline.run()
