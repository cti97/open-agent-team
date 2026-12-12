"""Holdout checks: authored with the contract, invisible to every worker.

The property that matters is not "a command runs" — it is that the builder
cannot read, weaken or reverse-engineer the check it is graded on.
"""

import json
import sys

import pytest

from oat import holdouts
from oat.config import load_config
from oat.demo import build_demo_repo, make_origin, write_gh_stub
from oat.pipeline import Pipeline, PipelineError, RunOptions
from oat.providers import MockProvider


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_parses_the_shapes_a_model_returns():
    assert [h.command for h in holdouts.parse({"holdouts": [
        {"name": "a", "command": "pytest -q"},
        {"id": "H2", "title": "b", "run": "python -c 1"},
        "python -c 2",
    ]})] == ["pytest -q", "python -c 1", "python -c 2"]

    mapping = holdouts.parse({"hidden_checks": {"h1": {"command": "true"}, "h2": "false"}})
    assert {h.id for h in mapping} == {"h1", "h2"}

    aliased = holdouts.parse({"holdout_checks": [
        {"name": "x", "cmd": "ls", "exit_code": 2, "stdout_contains": "README"}
    ]})
    assert aliased[0].expect_exit == 2
    assert aliased[0].expect_stdout == "README"

    assert holdouts.parse({}) == []
    assert holdouts.parse(None) == []


def test_duplicate_ids_are_disambiguated():
    parsed = holdouts.parse({"holdouts": [{"id": "H1", "command": "a"}, {"id": "H1", "command": "b"}]})
    assert [h.id for h in parsed] == ["H1", "H1-2"]


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("command", [
    "git fetch origin refs/heads/ai-team/holdouts/issue-1",
    "git ls-remote origin",
    "rm -rf /",
])
def test_a_holdout_may_not_reach_for_the_holdout_ref_or_wreck_the_box(command):
    parsed = holdouts.parse({"holdouts": [{"id": "H1", "name": "sneaky", "command": command}]})
    assert holdouts.problems(parsed)
    assert holdouts.acceptable(parsed) == []


def test_a_holdout_without_a_command_is_rejected():
    parsed = holdouts.parse({"holdouts": [{"id": "H1", "name": "empty"}]})
    assert any("no command" in problem for problem in holdouts.problems(parsed))


def test_a_reasonable_holdout_survives_validation():
    parsed = holdouts.parse({"holdouts": [
        {"id": "H1", "name": "multiplies", "command": "python -c 'assert 6 * 7 == 42'"}
    ]})
    assert holdouts.problems(parsed) == []
    assert len(holdouts.acceptable(parsed)) == 1


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #


def test_store_and_load_round_trip(git_repo):
    stored = holdouts.parse({"holdouts": [{"id": "H1", "name": "n", "command": "true"}]})
    path = holdouts.store(git_repo, 7, stored)
    assert path == git_repo / ".agent" / "holdouts" / "issue-7.json"
    loaded = holdouts.load(git_repo, 7)
    assert [h.command for h in loaded] == ["true"]
    assert holdouts.load(git_repo, 8) == []


def test_holdouts_never_reach_the_contract_file(git_repo):
    """The contract is committed to the branch every worker checks out."""
    from oat.contract import Contract, Task, render

    contract = Contract(
        issue=1, title="t", acceptance_criteria=["multiply works"],
        tasks=[Task(id="T1", role="backend-engineer", title="x", brief="y", files=["app/calc.py"])],
    )
    rendered = render(contract)
    assert "holdout" not in rendered.lower()


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def test_run_reports_pass_and_fail(git_repo):
    checks = [
        holdouts.Holdout(id="H1", name="ok", command=f"{sys.executable} -c \"print(7)\""),
        holdouts.Holdout(id="H2", name="bad", command=f"{sys.executable} -c \"raise SystemExit(3)\""),
        holdouts.Holdout(
            id="H3", name="exits 3 on purpose",
            command=f"{sys.executable} -c \"raise SystemExit(3)\"", expect_exit=3,
        ),
    ]
    results = holdouts.run(git_repo, checks, default_timeout_s=60)
    assert [r.passed for r in results] == [True, False, True]
    assert results[1].exit_code == 3
    assert not holdouts.all_passed(results)
    assert "bad" in holdouts.summary(results)


def test_expect_stdout_is_checked(git_repo):
    checks = [
        holdouts.Holdout(id="H1", name="prints", command=f"{sys.executable} -c \"print('hello')\"",
                         expect_stdout="hello"),
        holdouts.Holdout(id="H2", name="silent", command=f"{sys.executable} -c \"pass\"",
                         expect_stdout="hello"),
    ]
    results = holdouts.run(git_repo, checks)
    assert [r.passed for r in results] == [True, False]


def test_timeout_fails_the_check(git_repo):
    checks = [holdouts.Holdout(
        id="H1", name="sleeps", command=f"{sys.executable} -c \"import time; time.sleep(5)\"",
        timeout_s=1,
    )]
    results = holdouts.run(git_repo, checks)
    assert results[0].exit_code == 124
    assert not results[0].passed


# --------------------------------------------------------------------------- #
# Leak control
# --------------------------------------------------------------------------- #


def test_a_malformed_check_is_not_a_failing_build(git_repo):
    """`try:` after a semicolon is invalid Python: the check is broken, not the code."""
    broken = "import sys; from app.calc import power; try: power(2, 3); except TypeError: pass"
    results = holdouts.run(
        git_repo,
        [holdouts.Holdout(id="H1", name="bad inline python",
                          command=f'{sys.executable} -c "{broken}"')],
    )
    assert not results[0].passed
    assert "not valid Python" in results[0].invalid
    assert holdouts.malformed(results) == ["H1 (bad inline python): the inline command is not valid Python"]
    assert not holdouts.all_passed(results)
    assert "malformed" in holdouts.summary(results)


def test_a_broken_import_inside_the_project_is_a_normal_failure(git_repo):
    """Only `<string>` (the -c payload) counts; a SyntaxError in the project is the build's."""
    (git_repo / "broken_mod.py").write_text("def f(:\n    pass\n", encoding="utf-8")
    results = holdouts.run(
        git_repo,
        [holdouts.Holdout(id="H1", name="imports the module",
                          command=f'{sys.executable} -c "import broken_mod"')],
    )
    assert not results[0].passed
    assert results[0].invalid == ""
    assert holdouts.findings(results)


def test_a_missing_executable_is_malformed(git_repo):
    results = holdouts.run(
        git_repo, [holdouts.Holdout(id="H1", name="no such binary", command="definitely-not-a-binary --x")]
    )
    assert results[0].invalid


def test_findings_never_carry_the_command_or_the_output():
    results = [
        holdouts.HoldoutResult("H1", "rejects strings", 1, False,
                               "AssertionError: multiply('6', 7) returned 42"),
    ]
    finding_text = json.dumps(holdouts.findings(results))
    assert "rejects strings" in finding_text
    assert "multiply('6', 7) returned 42" not in finding_text
    assert "assert" not in finding_text.lower()


def test_checkpoint_records_do_not_carry_the_command():
    results = [holdouts.HoldoutResult("H1", "n", 0, True, "output")]
    assert holdouts.to_checkpoint(results) == [
        {"id": "H1", "name": "n", "exit_code": 0, "passed": True}
    ]


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def _pipeline(repo, base, provider, *, repairs=0, publish=False):
    config = load_config(repo / "oat.toml", root=repo)
    config.limits.max_repair_cycles = repairs
    return Pipeline(
        config, provider, RunOptions(issue=1, yes=True, publish=publish, base="main"),
        gh=str(base / "bin" / "gh"),
    )


def test_hidden_checks_run_and_are_recorded(tmp_path):
    from oat.demo import run_demo

    report, _ = run_demo(tmp_path / "demo")
    assert report.phase == "delivered"
    assert [item["id"] for item in report.holdouts] == ["H1", "H2", "H3"]
    assert all(item["passed"] for item in report.holdouts)
    # published detail is names + verdicts only
    assert "passed" in json.dumps(report.holdouts)
    assert "app.calc import multiply" not in json.dumps(report.holdouts)


def test_a_failing_holdout_stops_delivery_and_stays_hidden(tmp_path):
    base = tmp_path / "run"
    repo = base / "repo"
    build_demo_repo(repo)
    make_origin(repo, base / "origin.git")
    write_gh_stub(base / "bin")

    # Replace the hidden checks with one that can never pass.
    script = json.loads((repo / ".agent" / "mock-script.json").read_text())
    script["architect"][0]["tool_calls"][-1]["args"]["holdouts"] = [
        {
            "id": "H1",
            "name": "the build must satisfy the real criteria",
            "command": f"{sys.executable} -c \"raise SystemExit(1)\"",
            "expect_exit": 0,
        }
    ]
    (repo / ".agent" / "mock-script.json").write_text(json.dumps(script))

    pipeline = _pipeline(repo, base, MockProvider.from_file(str(repo / ".agent" / "mock-script.json")))
    with pytest.raises(PipelineError) as excinfo:
        pipeline.run()

    assert "holdouts=fail" in str(excinfo.value)
    assert pipeline.cp.phase == "integrated"  # never reached "verified"
    assert pipeline.cp.holdouts == [
        {"id": "H1", "name": "the build must satisfy the real criteria", "exit_code": 1, "passed": False}
    ]

    # The contract every worker read does not mention the check.
    contract = (repo / ".agent" / "worktrees" / "issue-1" / "integration"
                / "docs" / "work-items" / "issue-1.md").read_text()
    assert "raise SystemExit(1)" not in contract

    # Nor does anything a *builder* produced. The architect authored the checks, so
    # its own transcript holds the plan; only the implementers and the reviewer matter.
    builder_transcripts = "".join(
        path.read_text()
        for path in (repo / ".agent" / "state" / "issue-1" / "transcripts").glob("*.json")
        if not path.name.startswith("architect")
    )
    assert "raise SystemExit(1)" not in builder_transcripts
    assert "the build must satisfy the real criteria" in builder_transcripts  # the name is fair game
