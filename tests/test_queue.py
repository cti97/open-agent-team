"""The queue: atomic claims, durable attempt counters, and one issue per worker.

The claim has to survive two runners starting at the same second, so it is a git
ref *creation* — the server accepts exactly one writer — not a read-then-write.
"""

import json
import subprocess

import pytest

from oat import queue
from oat.config import load_config
from oat.demo import build_demo_repo, make_origin, run_demo, write_gh_stub
from oat.state import push_file_ref


@pytest.fixture
def repo(tmp_path):
    """A demo repo with a bare origin: claims need a remote to be atomic."""
    path = tmp_path / "repo"
    build_demo_repo(path)
    make_origin(path, tmp_path / "origin.git")
    return path


@pytest.fixture
def cfg(repo):
    config = load_config(repo / "oat.toml", root=repo)
    config.project.issue_source = "file"
    return config


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


# --------------------------------------------------------------------------- #
# Claiming
# --------------------------------------------------------------------------- #


def test_claim_is_unique_and_reports_the_holder(repo):
    ok, detail = queue.claim(repo, 1, "ai-team", owner="worker-a")
    assert ok, detail

    ok, detail = queue.claim(repo, 1, "ai-team", owner="worker-b")
    assert not ok
    assert "already claimed by worker-a" in detail

    holder = queue.read_claim(repo, 1, "ai-team")
    assert holder is not None and holder.owner == "worker-a"


def test_ref_creation_is_atomic_even_without_the_precheck(repo):
    """Two writers that both skipped the read: exactly one create succeeds."""
    payload = json.dumps({"issue": 1, "owner": "a"}).encode()
    first, _ = push_file_ref(repo, queue.claim_ref("ai-team", 1), "claim.json", payload,
                             "claim a", force=False)
    second, detail = push_file_ref(repo, queue.claim_ref("ai-team", 1), "claim.json", payload,
                                   "claim b", force=False)
    assert first
    assert not second
    assert "rejected" in detail.lower() or "fetch first" in detail.lower()


def test_release_then_reclaim(repo):
    assert queue.claim(repo, 1, "ai-team", owner="worker-a")[0]
    assert queue.release(repo, 1, "ai-team", owner="worker-a")[0]
    assert queue.read_claim(repo, 1, "ai-team") is None
    assert queue.claim(repo, 1, "ai-team", owner="worker-b")[0]


def test_you_cannot_release_someone_elses_claim_without_force(repo):
    assert queue.claim(repo, 1, "ai-team", owner="worker-a")[0]
    ok, detail = queue.release(repo, 1, "ai-team", owner="worker-b")
    assert not ok
    assert "--force" in detail
    assert queue.release(repo, 1, "ai-team", owner="worker-b", force=True)[0]


def test_expired_claim_is_reported_as_stale(repo):
    assert queue.claim(repo, 1, "ai-team", owner="worker-a", ttl_minutes=-1)[0]
    holder = queue.read_claim(repo, 1, "ai-team")
    assert holder is not None and holder.expired()


# --------------------------------------------------------------------------- #
# Counters
# --------------------------------------------------------------------------- #


def test_attempts_accumulate_and_escalate_at_the_cap(repo):
    first = queue.bump_attempts(repo, 1, "ai-team", "review failed", max_attempts=3)
    assert (first.attempts, first.escalated) == (1, False)
    second = queue.bump_attempts(repo, 1, "ai-team", "checks failed", max_attempts=3)
    assert (second.attempts, second.escalated) == (2, False)
    third = queue.bump_attempts(repo, 1, "ai-team", "turn limit", max_attempts=3)
    assert (third.attempts, third.escalated) == (3, True)
    assert queue.read_counters(repo, 1, "ai-team").last_error == "turn limit"


def test_resetting_the_counter_clears_escalation(repo):
    for _ in range(3):
        queue.bump_attempts(repo, 1, "ai-team", "boom", max_attempts=3)
    assert queue.read_counters(repo, 1, "ai-team").escalated
    assert queue.reset_counters(repo, 1, "ai-team")
    assert queue.read_counters(repo, 1, "ai-team").attempts == 0


# --------------------------------------------------------------------------- #
# The queue listing
# --------------------------------------------------------------------------- #


def test_inspect_explains_each_state(repo, cfg):
    # issue 2 exists as a request file only; issue 1 gets an approved contract in-tree
    (repo / "docs" / "work-items" / "issue-2.request.md").write_text("# Second issue\n\nbody\n")
    (repo / "docs" / "work-items" / "issue-1.md").write_text(
        "---\noat_contract: 1\nissue: 1\napproved: true\n---\n\n# Issue #1\n"
    )
    states = {item.issue: item.state for item in queue.inspect(cfg)}
    assert states == {1: "ready", 2: "needs-contract"}

    assert queue.claim(repo, 1, "ai-team", owner="worker-a")[0]
    assert {item.issue: item.state for item in queue.inspect(cfg)}[1] == "claimed"

    queue.release(repo, 1, "ai-team", force=True)
    for _ in range(3):
        queue.bump_attempts(repo, 1, "ai-team", "boom", max_attempts=3)
    states = {item.issue: item.state for item in queue.inspect(cfg)}
    assert states[1] == "escalated"


def test_an_unapproved_contract_is_not_ready(repo, cfg):
    (repo / "docs" / "work-items" / "issue-1.md").write_text(
        "---\noat_contract: 1\nissue: 1\napproved: false\n---\n\n# Issue #1\n"
    )
    item = queue.inspect(cfg)[0]
    assert item.state == "needs-approval"


def test_next_issue_skips_claimed_and_escalated(cfg, repo):
    (repo / "docs" / "work-items" / "issue-2.request.md").write_text("# Two\n")
    (repo / "docs" / "work-items" / "issue-3.request.md").write_text("# Three\n")
    for issue in (1, 2, 3):
        (repo / "docs" / "work-items" / f"issue-{issue}.md").write_text(
            f"---\noat_contract: 1\nissue: {issue}\napproved: true\n---\n\n# Issue #{issue}\n"
        )
    assert queue.next_issue(cfg).issue == 1
    assert queue.claim(repo, 1, "ai-team", owner="worker-a")[0]
    assert queue.next_issue(cfg).issue == 2
    for _ in range(3):
        queue.bump_attempts(repo, 2, "ai-team", "boom", max_attempts=3)
    assert queue.next_issue(cfg).issue == 3


def test_a_contract_on_the_integration_branch_counts_as_approved(cfg, repo):
    """The pipeline commits contracts to ai-team/issue-N, not to main."""
    branch = "ai-team/issue-1"
    _git(repo, "checkout", "-q", "-b", branch)
    path = repo / "docs" / "work-items" / "issue-1.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\noat_contract: 1\nissue: 1\napproved: true\n---\n\n# Issue #1\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "contract")
    _git(repo, "checkout", "-q", "main")

    assert queue.inspect(cfg)[0].state == "ready"


def test_a_delivered_issue_is_not_handed_out_again(tmp_path, cfg):
    report, base = run_demo(tmp_path / "demo")
    demo_cfg = load_config(base / "repo" / "oat.toml", root=base / "repo")
    demo_cfg.project.issue_source = "file"
    states = {item.issue: item.state for item in queue.inspect(demo_cfg)}
    assert states == {1: "delivered"}


def test_render_is_readable(cfg, repo):
    text = queue.render(queue.inspect(cfg), cfg.queue.max_attempts)
    assert "ISSUE" in text and "ready" in text


# --------------------------------------------------------------------------- #
# Policy: priority and capability labels
# --------------------------------------------------------------------------- #


def _queue_with_labels(repo, monkeypatch, labels_by_issue):
    """A queue whose issue labels come from a fixture instead of `gh`."""
    for number in labels_by_issue:
        (repo / "docs" / "work-items" / f"issue-{number}.md").write_text(
            f"---\noat_contract: 1\nissue: {number}\napproved: true\n---\n\n# Issue #{number}\n"
        )
    rows = [
        {"number": number, "title": f"Issue {number}", "labels": labels_by_issue[number]}
        for number in sorted(labels_by_issue)
    ]
    monkeypatch.setattr(queue, "_open_issues", lambda cfg: rows)
    return rows


def test_priority_labels_order_the_queue(repo, cfg, monkeypatch):
    cfg.queue.priority_labels = ["ai-team/p0", "ai-team/p1"]
    _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team"],
        2: ["ai-team", "ai-team/p1"],
        3: ["ai-team", "ai-team/p0"],
    })

    items = queue.inspect(cfg)
    assert [item.issue for item in items] == [3, 2, 1]
    assert (items[0].priority, items[0].priority_label) == (0, "ai-team/p0")
    assert (items[1].priority, items[1].priority_label) == (1, "ai-team/p1")
    assert items[2].priority == 2
    assert queue.next_issue(cfg).issue == 3

    text = queue.render(items, cfg.queue.max_attempts)
    assert "PRIO" in text and "p0" in text


def test_without_priority_labels_the_queue_stays_fifo(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team"],
        2: ["ai-team", "ai-team/p0"],
        3: ["ai-team"],
    })
    assert [item.issue for item in queue.inspect(cfg)] == [1, 2, 3]
    assert queue.next_issue(cfg).issue == 1


def test_capabilities_filter_what_a_worker_may_take(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team", "capability:python"],
        2: ["ai-team"],
        3: ["ai-team", "capability:docker", "capability:gpu"],
    })

    assert {item.issue: item.requires for item in queue.inspect(cfg)} == {
        1: ["python"], 2: [], 3: ["docker", "gpu"],
    }
    states = {item.issue: item.state for item in queue.inspect(cfg, {"python"})}
    assert states == {1: "ready", 2: "ready", 3: "needs-capability"}
    detail = next(item.detail for item in queue.inspect(cfg, {"python"}) if item.issue == 3)
    assert "docker" in detail and "gpu" in detail

    assert queue.next_issue(cfg, {"python"}).issue == 1
    assert queue.next_issue(cfg, {"docker"}).issue == 2
    assert queue.next_issue(cfg, {"python", "docker", "gpu"}).issue == 1
    # An empty capability set is a worker with no declared capabilities, not a wildcard.
    assert queue.next_issue(cfg, set()).issue == 2
    # No set at all is a human/tool that may take anything.
    assert queue.next_issue(cfg).issue == 1


def test_capability_labels_are_case_insensitive(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {1: ["ai-team", "capability:Python"]})
    assert queue.inspect(cfg, {"python"})[0].state == "ready"
    assert queue.next_issue(cfg, {"python"}).issue == 1


def test_a_claimed_issue_is_not_reclassified_by_capability(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {1: ["ai-team", "capability:python"]})
    assert queue.claim(repo, 1, cfg.project.branch_prefix, owner="worker-a")[0]
    item = queue.inspect(cfg, set())[0]
    assert item.state == "claimed" and "worker-a" in item.detail


def test_an_open_dependency_blocks_a_ready_issue(repo, cfg, monkeypatch):
    rows = _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team"],
        2: ["ai-team", "depends-on:1"],
        3: ["ai-team", "depends-on:2"],
    })
    states = {item.issue: item.state for item in queue.inspect(cfg)}
    assert states == {1: "ready", 2: "blocked", 3: "blocked"}
    assert queue.next_issue(cfg).issue == 1

    # Closing the first issue is what unblocks the second; the third still waits on it.
    rows[:] = [row for row in rows if row["number"] != 1]
    assert {item.issue: item.state for item in queue.inspect(cfg)} == {2: "ready", 3: "blocked"}
    assert queue.next_issue(cfg).issue == 2


def test_dependency_labels_that_are_not_numbers_are_ignored(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {1: ["ai-team", "depends-on:soon"]})
    item = queue.inspect(cfg)[0]
    assert item.depends_on == [] and item.state == "ready"


def test_the_umbrella_is_not_handed_out(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team", "ai-team/split"],
        2: ["ai-team"],
    })
    items = {item.issue: item for item in queue.inspect(cfg)}
    assert items[1].state == "split"
    assert "umbrella" in items[1].detail
    assert queue.next_issue(cfg).issue == 2


def test_file_source_reads_split_markers(repo, cfg):
    cfg.queue.priority_labels = ["ai-team/p0"]
    work = repo / "docs" / "work-items"
    (work / "issue-1.request.md").write_text(
        "# Umbrella\n\nbuild the thing\n\n<!-- oat:split-parent -->\n"
    )
    (work / "issue-2.request.md").write_text(
        "# Part one\n\nmake the API\n\n<!-- oat:capability python -->\n\n"
        "<!-- oat:priority 0 -->\n\n<!-- oat:depends-on 1 -->\n"
    )
    (work / "issue-2.md").write_text(
        "---\noat_contract: 1\nissue: 2\napproved: true\n---\n\n# Issue #2\n"
    )
    items = {item.issue: item for item in queue.inspect(cfg)}
    assert items[1].state == "split"
    assert items[2].requires == ["python"]
    assert items[2].priority_label == "ai-team/p0"
    assert items[2].depends_on == [1] and items[2].state == "blocked"
    assert queue.next_issue(cfg) is None


def test_render_shows_blocked_and_split(repo, cfg, monkeypatch):
    _queue_with_labels(repo, monkeypatch, {
        1: ["ai-team", "ai-team/split"],
        2: ["ai-team", "depends-on:1"],
    })
    text = queue.render(queue.inspect(cfg), cfg.queue.max_attempts)
    assert "split" in text and "blocked" in text


# --------------------------------------------------------------------------- #
# The worker's capability declaration (the CLI edge of the policy)
# --------------------------------------------------------------------------- #


def test_capabilities_flag_normalizes_and_beats_the_environment(monkeypatch):
    from argparse import Namespace

    from oat import cli

    monkeypatch.setenv("OAT_CAPABILITIES", "docker, gpu")
    assert cli._capabilities(Namespace(capability=["Python"])) == {"python"}


def test_capabilities_environment_splits_commas_and_spaces(monkeypatch):
    from argparse import Namespace

    from oat import cli

    monkeypatch.setenv("OAT_CAPABILITIES", "python, docker  gpu")
    assert cli._capabilities(Namespace(capability=None)) == {"python", "docker", "gpu"}


def test_no_declaration_is_a_wildcard_but_an_empty_one_is_not(monkeypatch):
    from argparse import Namespace

    from oat import cli

    monkeypatch.delenv("OAT_CAPABILITIES", raising=False)
    assert cli._capabilities(Namespace(capability=None)) is None
    assert cli._capabilities(Namespace(capability=[""])) == set()
    monkeypatch.setenv("OAT_CAPABILITIES", "")
    assert cli._capabilities(Namespace(capability=None)) == set()




# --------------------------------------------------------------------------- #
# The CLI loop: claim → run → release or escalate
# --------------------------------------------------------------------------- #


def _prepare_ready(repo, *, failing_checks: bool = False):
    cfg_path = repo / "oat.toml"
    text = cfg_path.read_text()
    if failing_checks:
        text = text.replace('test = ["', 'test = ["false && ', 1)
        if "[queue]" in text:
            text = text.replace("[queue]", "[queue]\nmax_attempts = 1", 1)
        else:
            text += "\n[queue]\nmax_attempts = 1\n"
    cfg_path.write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "cfg"],
                   cwd=repo, capture_output=True)  # nothing to commit is fine
    return load_config(cfg_path, root=repo)


def test_run_next_claims_runs_releases(tmp_path, monkeypatch):
    from oat import cli

    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    stub = write_gh_stub(tmp_path / "bin")
    _prepare_ready(repo)

    monkeypatch.chdir(repo)
    monkeypatch.setenv("OAT_OWNER", "worker-a")
    assert cli.main(["contract", "--issue", "1"]) == 0
    assert cli.main(["approve", "--issue", "1"]) == 0

    code = cli.main(["run", "--next", "--yes", "--gh", str(stub)])
    assert code == 0

    config = load_config(repo / "oat.toml", root=repo)
    assert queue.read_claim(repo, 1, config.project.branch_prefix) is None
    assert queue.read_counters(repo, 1, config.project.branch_prefix).attempts == 0
    assert queue.inspect(config)[0].state == "delivered"


def test_a_failed_queued_run_releases_and_escalates(tmp_path, monkeypatch):
    from oat import cli

    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    stub = write_gh_stub(tmp_path / "bin")
    config = _prepare_ready(repo, failing_checks=True)
    assert config.queue.max_attempts == 1

    monkeypatch.chdir(repo)
    monkeypatch.setenv("OAT_OWNER", "worker-a")
    assert cli.main(["contract", "--issue", "1"]) == 0
    assert cli.main(["approve", "--issue", "1"]) == 0

    code = cli.main(["run", "--next", "--yes", "--gh", str(stub)])
    assert code != 0

    reloaded = load_config(repo / "oat.toml", root=repo)
    prefix = reloaded.project.branch_prefix
    counters = queue.read_counters(repo, 1, prefix)
    assert counters.attempts == 1 and counters.escalated
    assert queue.read_claim(repo, 1, prefix) is None          # released for a human to see
    assert (repo / ".agent" / "state" / "issue-1" / "escalated.json").exists()
    assert queue.inspect(reloaded)[0].state == "escalated"


def test_an_unapproved_contract_does_not_spend_an_attempt(tmp_path, monkeypatch):
    """Exit 2 is a human gate, not a failure: release the claim, leave attempts alone."""
    from oat import cli

    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    write_gh_stub(tmp_path / "bin")
    config = _prepare_ready(repo)

    monkeypatch.setenv("OAT_OWNER", "worker-a")
    assert queue.claim(repo, 1, config.project.branch_prefix, owner="worker-a")[0]
    cli._after_claim(config, 1, 2, "worker-a")

    assert queue.read_claim(repo, 1, config.project.branch_prefix) is None
    assert queue.read_counters(repo, 1, config.project.branch_prefix).attempts == 0


def test_run_next_with_an_empty_queue_explains_itself(tmp_path, monkeypatch, capsys):
    from oat import cli

    repo = tmp_path / "repo"
    build_demo_repo(repo)
    make_origin(repo, tmp_path / "origin.git")
    write_gh_stub(tmp_path / "bin")
    _prepare_ready(repo)

    monkeypatch.chdir(repo)
    # no contract yet → nothing is ready
    assert cli.main(["run", "--next", "--yes"]) != 0
    out = capsys.readouterr().out
    assert "needs-contract" in out
