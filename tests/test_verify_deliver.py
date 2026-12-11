import pytest

from oat.contract import Contract, Task
from oat.deliver import build_pr_body, preflight
from oat.verify import (
    CheckResult,
    Verdict,
    all_passed,
    parse_verdict,
    route_findings,
    run_checks,
)


def contract():
    return Contract(
        issue=3,
        title="Add multiply",
        summary="Add a validated multiply helper.",
        acceptance_criteria=["multiply works", "bad input raises"],
        tasks=[
            Task(id="T1", role="backend-engineer", title="impl", brief="", files=["app/calc.py"]),
            Task(id="T2", role="test-engineer", title="tests", brief="", files=["tests/test_calc.py"]),
        ],
    )


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"verdict": "PASS", "summary": "ok"}, "PASS"),
        ({"verdict": "CHANGES_REQUESTED", "summary": "no"}, "CHANGES_REQUESTED"),
        ({"decision": "approve"}, "PASS"),
        ({"verdict": "lgtm"}, "PASS"),
        ({"verdict": "needs work"}, "CHANGES_REQUESTED"),
        ({}, "CHANGES_REQUESTED"),
        (None, "CHANGES_REQUESTED"),
    ],
)
def test_parse_verdict(payload, expected):
    assert parse_verdict(payload, "").verdict == expected


def test_parse_verdict_from_prose_json():
    verdict = parse_verdict(None, 'Verdict:\n```json\n{"verdict": "PASS", "summary": "fine"}\n```')
    assert verdict.passed
    assert verdict.summary == "fine"


def test_route_findings_uses_owner_then_file_ownership():
    verdict = Verdict(
        verdict="CHANGES_REQUESTED",
        findings=[
            {"file": "app/calc.py", "problem": "p", "required_fix": "f"},
            {"file": "tests/test_calc.py", "problem": "p", "required_fix": "f"},
            {"file": "unknown.py", "problem": "p", "required_fix": "f", "owner": "frontend-engineer"},
        ],
    )
    routed = route_findings(verdict, contract())
    assert len(routed["backend-engineer"]) == 1
    assert len(routed["test-engineer"]) == 1
    assert len(routed["frontend-engineer"]) == 1


def test_route_findings_falls_back_when_empty():
    verdict = Verdict(verdict="CHANGES_REQUESTED", summary="needs work")
    routed = route_findings(verdict, contract())
    assert "backend-engineer" in routed


def test_run_checks_records_exit_codes(tmp_path):
    results = run_checks(tmp_path, ["true", "false", "echo hi"])
    assert [r.exit_code for r in results] == [0, 1, 0]
    assert "hi" in results[2].output
    assert not all_passed(results)


def test_run_checks_with_no_commands():
    assert run_checks("/tmp", []) == []


def test_build_pr_body_contains_evidence_and_sha():
    checks = [CheckResult("pytest -q", 0, "5 passed")]
    verdict = Verdict(verdict="PASS", summary="looks good", reviewed_sha="abc1234")
    body = build_pr_body(
        contract(),
        candidate="abc1234567890",
        base="main",
        branch="ai-team/issue-3",
        checks=checks,
        verdict=verdict,
        handoffs=[],
        integrated_files=["app/calc.py"],
        repair_cycles=1,
        limitations=["no browser test"],
    )
    assert "Closes #3" in body
    assert "abc1234567890" in body
    assert "`pytest -q` → PASS" in body
    assert "Independent review: **PASS**" in body
    assert "1 repair cycle(s)" in body
    assert "no browser test" in body
    assert "draft" in body.lower()


def test_preflight_blocks_without_verification(tmp_path, git_repo, run_git):
    head = run_git("rev-parse", "HEAD")
    problems = preflight(
        git_repo, head, [CheckResult("pytest", 1, "")], Verdict(verdict="CHANGES_REQUESTED"), False
    )
    assert any("checks" in problem for problem in problems)
    assert any("review verdict" in problem for problem in problems)


def test_preflight_blocks_on_sha_mismatch(git_repo, run_git):
    head = run_git("rev-parse", "HEAD")
    problems = preflight(git_repo, "0" * 40, [CheckResult("pytest", 0, "")], Verdict(verdict="PASS"), True)
    assert any("verified SHA" in problem for problem in problems)


def test_preflight_blocks_on_dirty_tree(git_repo, run_git):
    head = run_git("rev-parse", "HEAD")
    (git_repo / "dirty.txt").write_text("x", encoding="utf-8")
    problems = preflight(git_repo, head, [CheckResult("pytest", 0, "")], Verdict(verdict="PASS"), True)
    assert any("not clean" in problem for problem in problems)
