import json

import pytest

from oat import queue, split
from oat.config import load_config
from oat.demo import build_demo_repo, write_gh_stub
from oat.providers import MockProvider


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    build_demo_repo(path)
    return path


@pytest.fixture
def cfg(repo):
    config = load_config(repo / "oat.toml", root=repo)
    config.project.issue_source = "file"
    return config


PLAN = {
    "parts": [
        {
            "key": "api",
            "title": "Add the API",
            "body": "Expose `GET /things` and cover it with a test.",
            "capabilities": ["python"],
        },
        {
            "key": "ui",
            "title": "Add the UI",
            "body": "Render the list returned by the API.",
            "depends_on": ["api"],
            "capabilities": ["frontend"],
        },
    ],
    "open_questions": [],
}


def _text(payload=None) -> str:
    return json.dumps(payload or PLAN)


def _approved(repo, issue: int) -> None:
    (repo / "docs" / "work-items" / f"issue-{issue}.md").write_text(
        f"---\noat_contract: 1\nissue: {issue}\napproved: true\n---\n\n# Issue #{issue}\n"
    )


# --------------------------------------------------------------------------- #
# The plan: model output, validated and ordered by code
# --------------------------------------------------------------------------- #


def test_a_plan_is_ordered_by_dependencies():
    plan = split.plan_from_text(_text(), parent=1)
    assert plan.parent == 1
    assert [part.key for part in plan.parts] == ["api", "ui"]
    assert [part.key for part in plan.ordered()] == ["api", "ui"]
    assert plan.parts[1].depends_on == ["api"]
    assert plan.parts[0].capabilities == ["python"]


def test_a_fenced_plan_is_read():
    plan = split.plan_from_text("Here is the plan:\n```json\n" + _text() + "\n```\n", parent=1)
    assert len(plan.parts) == 2


def test_a_cycle_is_rejected():
    payload = {"parts": [
        {"key": "a", "title": "A", "body": "a", "depends_on": ["b"]},
        {"key": "b", "title": "B", "body": "b", "depends_on": ["a"]},
    ]}
    with pytest.raises(split.SplitError, match="cycle"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_missing_dependency_is_rejected():
    payload = {"parts": [
        {"key": "a", "title": "A", "body": "a", "depends_on": ["nope"]},
        {"key": "b", "title": "B", "body": "b"},
    ]}
    with pytest.raises(split.SplitError, match="nope"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_self_dependency_is_rejected():
    payload = {"parts": [
        {"key": "a", "title": "A", "body": "a", "depends_on": ["a"]},
        {"key": "b", "title": "B", "body": "b"},
    ]}
    with pytest.raises(split.SplitError, match="itself"):
        split.plan_from_text(_text(payload), parent=1)


def test_duplicate_keys_are_rejected():
    payload = {"parts": [
        {"key": "a", "title": "A", "body": "a"},
        {"key": "a", "title": "B", "body": "b"},
    ]}
    with pytest.raises(split.SplitError, match="duplicate"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_part_without_a_body_is_rejected():
    payload = {"parts": [
        {"key": "a", "title": "A", "body": ""},
        {"key": "b", "title": "B", "body": "b"},
    ]}
    with pytest.raises(split.SplitError, match="body"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_plan_is_bounded():
    payload = {"parts": [
        {"key": f"p{i}", "title": f"Part {i}", "body": "b"} for i in range(split.MAX_PARTS + 1)
    ]}
    with pytest.raises(split.SplitError, match="at most"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_plan_needs_at_least_two_parts():
    payload = {"parts": [{"key": "a", "title": "A", "body": "a"}]}
    with pytest.raises(split.SplitError, match="at least"):
        split.plan_from_text(_text(payload), parent=1)


def test_a_provider_plan_is_asked_as_the_architect(cfg):
    provider = MockProvider({"architect": [{"content": "```json\n" + _text() + "\n```"}]})
    plan = split.plan(cfg, provider, {"number": 1, "title": "Umbrella", "body": "do it", "labels": []})
    assert [part.key for part in plan.parts] == ["api", "ui"]
    assert provider.calls[0]["role"] == "architect"


def test_a_provider_that_does_not_return_json_is_rejected(cfg):
    provider = MockProvider({"architect": [{"content": "I would split it somehow."}]})
    with pytest.raises(split.SplitError, match="JSON"):
        split.plan(cfg, provider, {"number": 1, "title": "Umbrella", "body": "do it", "labels": []})


def test_the_split_uses_the_architect_model(cfg):
    cfg.roles["architect"].model = "big-model"
    provider = MockProvider({"architect": [{"content": _text()}]})
    split.plan(cfg, provider, {"number": 1, "title": "Umbrella", "body": "do it", "labels": []})
    assert provider.calls[0]["model"] == "big-model"


# --------------------------------------------------------------------------- #
# Reading the parent and creating linked issues
# --------------------------------------------------------------------------- #


def test_read_parent_from_a_request_file(cfg, repo):
    parent = split.read_parent(cfg, 1)
    assert parent["number"] == 1
    assert "multiply" in parent["title"].lower()


def test_file_mode_creates_linked_request_files(cfg, repo):
    plan = split.plan_from_text(_text(), parent=1)
    parts, problems = split.create(cfg, plan)
    assert problems == []
    assert [part.issue for part in parts] == [2, 3]

    work = repo / "docs" / "work-items"
    first = (work / "issue-2.request.md").read_text()
    second = (work / "issue-3.request.md").read_text()
    parent = (work / "issue-1.request.md").read_text()
    assert "Part of #1" in first and "<!-- oat:depends-on" not in first
    assert "Part of #1" in second and "Depends on #2" in second
    assert "<!-- oat:depends-on 2 -->" in second
    assert "<!-- oat:split-parent -->" in parent

    states = {item.issue: item.state for item in queue.inspect(cfg)}
    assert states[1] == "split"
    assert states[2] == "needs-contract" and states[3] == "needs-contract"

    _approved(repo, 2)
    _approved(repo, 3)
    items = {item.issue: item for item in queue.inspect(cfg)}
    assert items[2].state == "ready"
    assert items[3].state == "blocked"
    assert items[3].depends_on == [2]
    assert queue.next_issue(cfg).issue == 2

    # Closing the dependency is the only thing that unblocks its dependent.
    (work / "issue-2.request.md").unlink()
    assert queue.next_issue(cfg).issue == 3


def test_gh_mode_creates_labelled_issues(repo, tmp_path):
    stub = write_gh_stub(tmp_path / "bin")
    (tmp_path / "bin" / "gh-issue-view.json").write_text(json.dumps({
        "number": 9, "title": "Umbrella", "body": "do it", "labels": [{"name": "ai-team"}],
    }))
    config = load_config(repo / "oat.toml", root=repo)
    config.project.issue_source = "gh"
    config.queue.priority_labels = ["ai-team/p0"]
    parent = split.read_parent(config, 9, gh=str(stub))
    payload = {"parts": [
        {"key": "api", "title": "Add the API", "body": "api", "priority": 0,
         "capabilities": ["python"]},
        {"key": "ui", "title": "Add the UI", "body": "ui", "depends_on": ["api"]},
    ]}
    plan = split.plan_from_text(json.dumps(payload), parent=9)
    parts, problems = split.create(config, plan, gh=str(stub))
    assert problems == []
    assert [part.issue for part in parts] == [1, 2]

    calls = json.loads((tmp_path / "bin" / "gh-calls.json").read_text())
    creates = [call for call in calls if call[:2] == ["issue", "create"]]
    assert len(creates) == 2
    assert "--label" in creates[0] and "ai-team" in creates[0]
    assert "capability:python" in creates[0]
    assert "ai-team/p0" in creates[0]
    assert "depends-on:1" in creates[1]
    assert ["issue", "edit", "9", "--add-label", "ai-team/split"] in calls


def test_create_rejects_a_priority_that_has_no_label(cfg, repo):
    cfg.queue.priority_labels = []
    payload = {"parts": [
        {"key": "api", "title": "A", "body": "a", "priority": 0},
        {"key": "ui", "title": "B", "body": "b", "depends_on": ["api"]},
    ]}
    plan = split.plan_from_text(json.dumps(payload), parent=1)
    with pytest.raises(split.SplitError, match="priority"):
        split.create(cfg, plan)


def test_dry_run_text_lists_the_parts_and_their_edges():
    plan = split.plan_from_text(_text(), parent=1)
    text = split.render_plan(plan)
    assert "Add the API" in text and "Add the UI" in text
    assert "api" in text and "ui" in text
    assert "depends on api" in text


def test_cli_split_prints_until_create_is_requested(repo, monkeypatch, capsys):
    from oat import cli

    (repo / ".agent" / "mock-script.json").write_text(
        json.dumps({"architect": [{"content": _text()}]})
    )
    monkeypatch.chdir(repo)

    assert cli.main(["split", "--issue", "1"]) == 0
    out = capsys.readouterr().out
    assert "Nothing filed" in out
    assert not (repo / "docs" / "work-items" / "issue-2.request.md").exists()

    assert cli.main(["split", "--issue", "1", "--create"]) == 0
    assert (repo / "docs" / "work-items" / "issue-2.request.md").exists()


def test_open_questions_block_create_until_forced(repo, monkeypatch, capsys):
    from oat import cli

    payload = dict(PLAN)
    payload["open_questions"] = ["Should the API be versioned?"]
    (repo / ".agent" / "mock-script.json").write_text(
        json.dumps({"architect": [{"content": json.dumps(payload)}]})
    )
    monkeypatch.chdir(repo)

    assert cli.main(["split", "--issue", "1", "--create"]) == 1
    assert "open questions" in capsys.readouterr().err
    assert not (repo / "docs" / "work-items" / "issue-2.request.md").exists()

    assert cli.main(["split", "--issue", "1", "--create", "--force"]) == 0
    assert (repo / "docs" / "work-items" / "issue-2.request.md").exists()
