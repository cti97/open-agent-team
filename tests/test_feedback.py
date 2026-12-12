"""Closed feedback: a run's own limitations become issues for the queue.

The loop is only closed if the team's output is an input. What matters is that it is
idempotent (one issue per signal, ever) and bounded (a bad run cannot flood the queue).
"""

import json

import pytest

from oat import feedback
from oat.config import load_config
from oat.demo import build_demo_repo, make_origin, run_demo, write_gh_stub


@pytest.fixture
def cfg(tmp_path):
    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    config = load_config(repo / "oat.toml", root=repo)
    config.project.issue_source = "file"
    return config


# --------------------------------------------------------------------------- #
# What counts as a signal
# --------------------------------------------------------------------------- #


def test_every_limitation_becomes_a_named_issue():
    notes = [
        "T1 (backend-engineer) edited files it does not own: app/calc.py",
        "the test files themselves were changed; inspect them before trusting the suite",
        "the review returned PASS without itemised findings",
    ]
    items = feedback.from_notes(4, notes)
    assert [item.source for item in items] == ["note", "note", "note"]
    assert items[0].title.startswith("Ownership violation")
    assert items[1].title.startswith("Tests changed")
    assert "issue=4" in items[0].body
    assert len({item.key for item in items}) == 3


def test_duplicate_and_empty_notes_collapse():
    notes = ["same thing", "same thing", "   ", ""]
    assert len(feedback.from_notes(1, notes)) == 1


def test_review_findings_are_filed_with_their_location():
    items = feedback.from_findings(2, [
        {"message": "unused import", "severity": "minor", "file": "app/calc.py", "line": 3},
        {"message": "", "severity": "minor"},
        {"note": "different key", "severity": "minor"},
    ])
    assert len(items) == 1
    assert items[0].title == "unused import"
    assert "`app/calc.py:3`" in items[0].body
    assert items[0].source == "review"


def test_only_failing_post_merge_checks_become_issues():
    items = feedback.from_post_merge(9, [
        {"name": "test", "conclusion": "SUCCESS"},
        {"name": "lint", "conclusion": "FAILURE", "detailsUrl": "https://ci/1"},
        {"name": "deploy", "conclusion": "NEUTRAL"},
        {"name": "e2e", "conclusion": "TIMED_OUT"},
    ], pr="PR #12")
    assert [item.title for item in items] == [
        "Post-merge check failed: lint",
        "Post-merge check failed: e2e",
    ]
    assert "https://ci/1" in items[0].body
    assert "PR #12" in items[0].body


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #


def test_files_a_request_file_and_records_the_ledger(cfg):
    item = feedback.from_notes(1, ["the test files themselves were changed"])[0]
    ok, destination = feedback.file_feedback(cfg, 1, item)
    assert ok
    assert destination == "docs/work-items/issue-2.request.md"

    path = cfg.root / destination
    assert path.exists()
    text = path.read_text()
    assert text.startswith("# Tests changed in the same commit")
    assert "<!-- oat:feedback issue=1 key=" in text

    ok, again = feedback.file_feedback(cfg, 1, item)
    assert not ok
    assert "already filed" in again


def test_new_issues_continue_the_numbering(cfg):
    (cfg.root / "docs" / "work-items" / "issue-7.request.md").write_text("# seven\n")
    assert feedback.next_issue_number(cfg) == 8


def test_the_cap_keeps_one_bad_run_from_flooding_the_queue(cfg):
    (cfg.root / ".agent" / "state" / "issue-1").mkdir(parents=True, exist_ok=True)
    (cfg.root / ".agent" / "state" / "issue-1" / "report.json").write_text(json.dumps({
        "issue": 1,
        "notes": [f"problem {i}" for i in range(9)],
        "findings": [],
    }))
    cfg.queue.max_feedback_per_run = 2
    items, problems = feedback.collect(cfg, 1)
    assert len(items) == 2
    assert any("raise queue.max_feedback_per_run" in problem for problem in problems)


def test_an_issue_without_a_report_files_nothing(cfg):
    items, problems = feedback.collect(cfg, 42)
    assert items == []
    assert "no report yet" in problems[0]


def test_gh_mode_uses_issue_create(cfg, tmp_path):
    stub = write_gh_stub(tmp_path / "bin")
    cfg.project.issue_source = "gh"
    item = feedback.from_notes(1, ["the review returned PASS without itemised findings"])[0]
    ok, destination = feedback.file_feedback(cfg, 1, item, gh=str(stub))
    assert ok
    assert destination.endswith("/issues/1")

    calls = json.loads((tmp_path / "bin" / "gh-calls.json").read_text())
    create = next(call for call in calls if call[:2] == ["issue", "create"])
    assert "--label" in create and "ai-team/feedback" in create


def test_post_merge_feedback_needs_a_merged_pr(cfg, tmp_path):
    stub = write_gh_stub(tmp_path / "bin")
    (tmp_path / "bin" / "gh-pr-view.json").write_text(json.dumps({
        "state": "OPEN", "mergedAt": None, "statusCheckRollup": [],
    }))
    items, problems = feedback.collect(cfg, 1, pr="12", gh=str(stub))
    assert all(item.source != "post-merge" for item in items)
    assert not any("not merged" in problem for problem in problems)


def test_a_failing_post_merge_check_is_reported_from_gh(cfg, tmp_path):
    stub = write_gh_stub(tmp_path / "bin")
    (tmp_path / "bin" / "gh-pr-view.json").write_text(json.dumps({
        "state": "MERGED",
        "mergedAt": "2026-12-12T10:00:00Z",
        "statusCheckRollup": [
            {"name": "pytest", "conclusion": "SUCCESS", "detailsUrl": ""},
            {"name": "lint", "conclusion": "FAILURE", "detailsUrl": "https://ci/9"},
        ],
    }))
    items, problems = feedback.collect(cfg, 1, pr="12", gh=str(stub))
    post = [item for item in items if item.source == "post-merge"]
    assert [item.title for item in post] == ["Post-merge check failed: lint"]
    assert problems == []


# --------------------------------------------------------------------------- #
# The loop actually closes
# --------------------------------------------------------------------------- #


def test_a_demo_run_files_its_limitations_and_the_queue_sees_them(tmp_path):
    report, base = run_demo(tmp_path / "demo")
    repo = base / "repo"
    config = load_config(repo / "oat.toml", root=repo)
    config.project.issue_source = "file"

    assert report.notes, "the demo run records at least the changed-test-files note"

    items, problems = feedback.collect(config, 1)
    assert items
    filed = []
    for item in items:
        ok, destination = feedback.file_feedback(config, 1, item)
        assert ok, destination
        filed.append(destination)

    # they are real request files, so the queue already offers them
    numbers = sorted(int(path.split("issue-")[1].split(".")[0]) for path in filed)
    assert numbers[0] == 2
    states = {item.issue: item.state for item in __import__("oat.queue", fromlist=["queue"]).inspect(config)}
    for number in numbers:
        assert states[number] == "needs-contract"

    # and re-running files nothing twice
    again, _ = feedback.collect(config, 1)
    assert again == []
