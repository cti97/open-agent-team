"""`oat node`: oat as a night shift manager harness.

The protocol is nsm's (internal/agent/command.go): a brief file, no node token, exit 0 done,
exit 75 asks a human, and NSM_USAGE.json optional — absent means *unknown*, never zero.
"""

import json
import os

import pytest

from oat import node, queue
from oat.config import load_config
from oat.demo import build_demo_repo, make_origin, write_gh_stub


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    build_demo_repo(path)
    make_origin(path, tmp_path / "origin.git")
    return path


def _env(tmp_path, brief: str = "#1 add multiply\n\nplease add multiply\n", **extra):
    # Faithful to nsm: the brief is a 0600 file inside the per-run workspace, and it is
    # how the harness learns what to do (never a command line, which `ps` can read).
    workdir = tmp_path / "run-1"
    workdir.mkdir(exist_ok=True)
    brief_path = workdir / "BRIEF.md"
    brief_path.write_text(brief)
    environ = {
        "NSM_ITEM_ID": "item-7",
        "NSM_RUN_ID": "run-9",
        "NSM_TITLE": "#1 add multiply",
        "NSM_ATTEMPT": "1",
        "NSM_BRIEF_FILE": str(brief_path),
        "NSM_WORKDIR": str(workdir),
    }
    environ.update(extra)
    return environ, workdir


# --------------------------------------------------------------------------- #
# Reading the handover
# --------------------------------------------------------------------------- #


def test_a_missing_brief_file_says_how_to_run_instead(tmp_path):
    with pytest.raises(node.NodeError) as excinfo:
        node.read_invocation({"NSM_ITEM_ID": "item-1"})
    message = str(excinfo.value)
    assert "NSM_BRIEF_FILE is not set" in message
    assert "oat run --issue" in message and "nsm agent run" in message


def test_the_item_carries_its_identity(tmp_path):
    environ, _ = _env(tmp_path)
    invocation = node.read_invocation(environ)
    assert (invocation.item_id, invocation.run_id, invocation.attempt) == ("item-7", "run-9", 1)
    assert invocation.brief.startswith("#1 add multiply")


def test_the_issue_comes_from_the_title_first(tmp_path):
    assert node.issue_from("#123 fix the thing", "issue #999 elsewhere") == 123
    assert node.issue_from("", "see issue 42 for context") == 42
    assert node.issue_from("nothing here", "") is None


def test_the_root_has_to_be_a_checkout(tmp_path):
    with pytest.raises(node.NodeError) as excinfo:
        node.resolve_root(str(tmp_path / "not-a-repo"), {})
    assert "--repo" in str(excinfo.value)


def test_oat_repo_env_is_honoured(repo):
    assert node.resolve_root(None, {"OAT_REPO": str(repo)}) == repo


# --------------------------------------------------------------------------- #
# The item becomes a work item
# --------------------------------------------------------------------------- #


def test_the_brief_becomes_the_request_file_when_there_is_none(repo, tmp_path):
    cfg = load_config(repo / "oat.toml", root=repo)
    cfg.project.issue_source = "file"
    path = repo / "docs" / "work-items" / "issue-1.request.md"
    path.unlink()
    environ, _ = _env(tmp_path, brief="add multiply to the calculator")
    invocation = node.read_invocation(environ)
    created = node.ensure_request(cfg, 1, invocation)
    assert created == path
    assert "add multiply to the calculator" in path.read_text()


def test_an_existing_request_is_left_alone(repo, tmp_path):
    cfg = load_config(repo / "oat.toml", root=repo)
    cfg.project.issue_source = "file"
    original = (repo / "docs" / "work-items" / "issue-1.request.md").read_text()
    environ, _ = _env(tmp_path)
    assert node.ensure_request(cfg, 1, node.read_invocation(environ)) is None
    assert (repo / "docs" / "work-items" / "issue-1.request.md").read_text() == original


# --------------------------------------------------------------------------- #
# Token accounting: unknown is not zero
# --------------------------------------------------------------------------- #


def test_usage_is_written_only_when_the_endpoint_reported_numbers():
    class Report:
        def __init__(self, tokens):
            self.tokens = tokens

    assert node.usage_payload(Report({"prompt": 120, "completion": 30, "source": "reported"})) == {
        "tokens_in": 120, "tokens_out": 30,
    }
    # the endpoint answered without a usage block: say nothing, do not claim zero
    assert node.usage_payload(Report({"prompt": 0, "completion": 0, "source": "unknown"})) is None
    assert node.usage_payload(Report({})) is None


def test_the_escalation_line_is_one_line():
    line = node.escalate("approve_contract", "the contract\nfor issue #1 is waiting")
    assert line == "NSM-ESCALATE: approve_contract | the contract for issue #1 is waiting"


# --------------------------------------------------------------------------- #
# End to end through the CLI, the way the board would run it
# --------------------------------------------------------------------------- #


def test_a_delivered_item_exits_zero_and_reports_usage(tmp_path, monkeypatch, repo, capsys):
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")
    environ, workdir = _env(tmp_path)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo), "--yes", "--gh", str(stub)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "phase=delivered" in out
    assert "verdict=PASS" in out
    assert "token accounting: unknown" in out          # the scripted model reports no usage
    assert not (workdir / node.USAGE_FILE).exists()


def test_an_unapproved_contract_asks_for_a_human_with_exit_75(tmp_path, monkeypatch, repo, capsys):
    from oat import cli

    write_gh_stub(tmp_path / "bin")
    environ, workdir = _env(tmp_path)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo)])       # no --yes: the gate is a human
    out = capsys.readouterr().out
    assert code == node.ESCALATE_EXIT, out
    assert "NSM-ESCALATE: approve_contract |" in out
    assert (workdir / "BRIEF.md").exists()                # the board's brief is untouched


def test_a_live_queue_claim_blocks_the_board(tmp_path, monkeypatch, repo, capsys):
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")
    cfg = load_config(repo / "oat.toml", root=repo)
    assert queue.claim(repo, 1, cfg.project.branch_prefix, owner="queue-worker")[0]
    environ, _ = _env(tmp_path)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo), "--yes", "--gh", str(stub)])
    err = capsys.readouterr()
    assert code == 1
    assert "must not both drive this repo" in (err.out + err.err)


def test_an_item_that_names_no_issue_is_refused(tmp_path, monkeypatch, repo, capsys):
    from oat import cli

    environ, _ = _env(tmp_path, brief="do something useful", )
    environ["NSM_TITLE"] = "do something useful"
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo)])
    out = capsys.readouterr()
    assert code == 1
    assert "does not name an issue" in (out.out + out.err)


def test_the_report_carries_where_the_token_numbers_came_from(tmp_path, monkeypatch, repo):
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")
    environ, _ = _env(tmp_path)
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    assert cli.main(["node", "--repo", str(repo), "--yes", "--gh", str(stub)]) == 0
    report = json.loads((repo / ".agent" / "state" / "issue-1" / "report.json").read_text())
    assert report["tokens"]["source"] in {"reported", "unknown"}
    assert "turns" in report["tokens"]


# --------------------------------------------------------------------------- #
# A second attempt: the board requeued it, but it does not say why
# --------------------------------------------------------------------------- #


def test_a_retry_still_asks_by_default(tmp_path, monkeypatch, repo, capsys):
    """Fail closed: attempt > 1 alone must not approve a contract nobody read."""
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")
    environ, _ = _env(tmp_path, NSM_ATTEMPT="2")
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo), "--gh", str(stub)])
    out = capsys.readouterr().out
    assert code == node.ESCALATE_EXIT
    assert "NSM-ESCALATE: approve_contract" in out


def test_approve_on_retry_completes_the_item(tmp_path, monkeypatch, repo, capsys):
    """The pairing's opt-in: a command harness cannot see the board's grant, so the
    operator says out loud that a requeued item carries its approval."""
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")

    # attempt 1 escalates and leaves the checkpoint at 'contract'
    environ, _ = _env(tmp_path, NSM_ATTEMPT="1")
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["node", "--repo", str(repo), "--gh", str(stub)]) == node.ESCALATE_EXIT

    # attempt 2, with the operator's flag: resume and deliver
    environ, _ = _env(tmp_path, NSM_ATTEMPT="2")
    environ["NSM_RUN_ID"] = "run-10"
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    code = cli.main(["node", "--repo", str(repo), "--gh", str(stub), "--approve-on-retry"])
    assert code == 0, capsys.readouterr().out
    assert "phase=delivered" in capsys.readouterr().out


def test_a_board_that_states_the_grant_is_believed(tmp_path, monkeypatch, repo):
    from oat import node as oat_node

    invocation = oat_node.read_invocation({"NSM_BRIEF_FILE": "/dev/null", "NSM_APPROVED": "1"})
    assert invocation.approved is True
    assert oat_node.read_invocation({"NSM_BRIEF_FILE": "/dev/null"}).approved is False


# --------------------------------------------------------------------------- #
# The grant is action-scoped: only the action this harness asks for answers
# --------------------------------------------------------------------------- #


def test_the_action_grant_is_read():
    from oat import node as oat_node

    invocation = oat_node.read_invocation({
        "NSM_BRIEF_FILE": "/dev/null",
        "NSM_APPROVED_ACTION": node.CONTRACT_ACTION,
    })
    assert invocation.approved_action == node.CONTRACT_ACTION
    assert oat_node.read_invocation({"NSM_BRIEF_FILE": "/dev/null"}).approved_action == ""


def test_a_grant_for_another_action_still_asks(tmp_path, monkeypatch, repo, capsys):
    """An approval to file an item is not an approval to change a contract."""
    from oat import cli

    write_gh_stub(tmp_path / "bin")
    environ, _ = _env(tmp_path, NSM_APPROVED_ACTION="file_item")
    for key, value in environ.items():
        monkeypatch.setenv(key, value)

    code = cli.main(["node", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == node.ESCALATE_EXIT, out
    assert "NSM-ESCALATE: approve_contract" in out


def test_the_action_grant_completes_the_item(tmp_path, monkeypatch, repo, capsys):
    """The board's own grant replaces --approve-on-retry: attempt 2 carries the action."""
    from oat import cli

    stub = write_gh_stub(tmp_path / "bin")

    environ, _ = _env(tmp_path, NSM_ATTEMPT="1")
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    assert cli.main(["node", "--repo", str(repo), "--gh", str(stub)]) == node.ESCALATE_EXIT

    environ, _ = _env(
        tmp_path, NSM_ATTEMPT="2", NSM_RUN_ID="run-11",
        NSM_APPROVED_ACTION=node.CONTRACT_ACTION,
    )
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    code = cli.main(["node", "--repo", str(repo), "--gh", str(stub)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "phase=delivered" in out
