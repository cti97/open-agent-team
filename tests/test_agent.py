import json

import pytest

from oat.agent import Agent, Budget, BudgetExceeded
from oat.config import Config, ProviderConfig, RoleConfig
from oat.providers import MockProvider
from oat.tools import ToolContext


def make_config(tool_mode="native", max_turns=6):
    config = Config(provider=ProviderConfig(tool_mode=tool_mode))
    config.roles["backend-engineer"] = RoleConfig(name="backend-engineer", max_turns=max_turns)
    return config


def test_agent_writes_a_file_then_finishes(tmp_path):
    config = make_config()
    provider = MockProvider(
        {
            "backend-engineer": [
                {"tool_calls": [{"name": "write_file", "args": {"path": "out.txt", "content": "hello"}}]},
                {"tool_calls": [{"name": "done", "args": {"summary": "wrote out.txt"}}]},
            ]
        }
    )
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    agent = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=6))
    result = agent.run("write out.txt")

    assert result.ok
    assert result.summary == "wrote out.txt"
    assert (tmp_path / "out.txt").read_text() == "hello"
    assert [entry["tool"] for entry in result.tool_log] == ["write_file"]


def test_terminal_call_does_not_skip_work_in_the_same_message(tmp_path):
    """Regression: `done` alongside edits must not short-circuit the edits."""
    config = make_config()
    provider = MockProvider(
        {
            "backend-engineer": [
                {
                    "tool_calls": [
                        {"name": "write_file", "args": {"path": "a.txt", "content": "x"}},
                        {"name": "write_file", "args": {"path": "b.txt", "content": "y"}},
                        {"name": "done", "args": {"summary": "both files"}},
                    ]
                }
            ]
        }
    )
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=4)).run("go")

    assert result.ok
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.txt").exists()


def test_agent_gets_one_nudge_when_it_answers_in_prose(tmp_path):
    config = make_config()
    provider = MockProvider(
        {
            "backend-engineer": [
                {"content": "I will think about it."},
                {"tool_calls": [{"name": "done", "args": {"summary": "done thinking"}}]},
            ]
        }
    )
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=6)).run("go")

    assert result.ok
    assert len(provider.calls) == 2
    assert result.turns == 2


def test_turn_limit_is_enforced(tmp_path):
    config = make_config(max_turns=2)
    provider = MockProvider(
        {
            "backend-engineer": [
                {"tool_calls": [{"name": "list_dir", "args": {}}]},
                {"tool_calls": [{"name": "list_dir", "args": {}}]},
                {"tool_calls": [{"name": "done", "args": {"summary": "never"}}]},
            ]
        }
    )
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=2)).run("go")
    assert not result.ok
    assert "turn limit" in (result.error or "")


def test_tool_errors_are_fed_back_then_abort(tmp_path):
    config = make_config(max_turns=20)
    bad = {"tool_calls": [{"name": "read_file", "args": {"path": "missing.txt"}}]}
    provider = MockProvider({"backend-engineer": [bad] * 10})
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=20)).run("go")
    assert not result.ok
    assert "repeated tool failures" in (result.error or "")


def test_budget_shared_across_agents(tmp_path):
    budget = Budget(max_turns=3)
    config = make_config()
    provider = MockProvider({"backend-engineer": [{"tool_calls": [{"name": "list_dir", "args": {}}]}] * 5})
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    first = Agent(config, provider, ctx, "backend-engineer", budget).run("go")
    second = Agent(config, provider, ctx, "backend-engineer", budget).run("go")
    assert not second.ok
    assert "budget exhausted" in (second.error or "")


def test_cost_cap_is_enforced(tmp_path):
    config = make_config()
    provider = MockProvider({"backend-engineer": [{"tool_calls": [{"name": "list_dir", "args": {}}]}] * 3})

    class ExpensiveProvider(MockProvider):
        def chat(self, *args, **kwargs):
            response = super().chat(*args, **kwargs)
            response.usage = {"prompt_tokens": 2_000_000, "completion_tokens": 2_000_000}
            return response

    budget = Budget(max_turns=10, max_cost_usd=1.0, price_in_per_mtok=1.0, price_out_per_mtok=1.0)
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, ExpensiveProvider(), ctx, "backend-engineer", budget).run("go")
    assert not result.ok
    assert "max_cost_usd" in (result.error or "")


def test_json_mode_protocol_round_trip(tmp_path):
    config = make_config(tool_mode="json")
    provider = MockProvider(
        {
            "backend-engineer": [
                {"content": '```json\n{"tool": "write_file", "args": {"path": "j.txt", "content": "z"}}\n```'},
                {"content": '```json\n{"tool": "done", "args": {"summary": "json mode worked"}}\n```'},
            ]
        }
    )
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    agent = Agent(config, provider, ctx, "backend-engineer", Budget(max_turns=6))
    result = agent.run("go")
    assert result.ok
    assert (tmp_path / "j.txt").read_text() == "z"


def test_transcript_is_written(tmp_path):
    config = make_config()
    provider = MockProvider({"backend-engineer": [{"tool_calls": [{"name": "done", "args": {"summary": "s"}}]}]})
    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    path = tmp_path / "t.json"
    Agent(config, provider, ctx, "backend-engineer", Budget(), transcript_path=path).run("go")
    data = json.loads(path.read_text())
    assert data["role"] == "backend-engineer"
    assert data["result"]["ok"] is True


def test_read_only_role_cannot_write(tmp_path):
    config = make_config()
    provider = MockProvider(
        {"code-reviewer": [
            {"tool_calls": [{"name": "write_file", "args": {"path": "x.txt", "content": "nope"}}]},
            {"tool_calls": [{"name": "submit_verdict", "args": {"verdict": "PASS", "summary": "ok"}}]},
        ]}
    )
    ctx = ToolContext(root=tmp_path, role="code-reviewer", allow_write=False, allow_bash=False)
    result = Agent(config, provider, ctx, "code-reviewer", Budget()).run("review")
    assert not (tmp_path / "x.txt").exists()
    assert result.tool_log[0]["is_error"] is True
    assert result.payload["verdict"] == "PASS"


def test_transient_provider_glitch_is_retried(tmp_path):
    """Ollama returns 500 ("error parsing tool call") when the model truncates its
    own tool-call JSON. The loop must re-ask instead of failing the role."""
    from oat.providers import ProviderError

    config = make_config()

    class GlitchyProvider(MockProvider):
        def __init__(self):
            super().__init__({"backend-engineer": [
                {"tool_calls": [{"name": "write_file", "args": {"path": "g.txt", "content": "ok"}}]},
                {"tool_calls": [{"name": "done", "args": {"summary": "recovered"}}]},
            ]})
            self.failed_once = False

        def chat(self, *args, **kwargs):
            if not self.failed_once:
                self.failed_once = True
                raise ProviderError("HTTP 500: error parsing tool call", transient=True)
            return super().chat(*args, **kwargs)

    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, GlitchyProvider(), ctx, "backend-engineer", Budget(max_turns=8)).run("go")

    assert result.ok
    assert result.summary == "recovered"
    assert (tmp_path / "g.txt").read_text() == "ok"


def test_fatal_provider_error_stops_the_role(tmp_path):
    from oat.providers import ProviderError

    config = make_config()

    class DeadProvider(MockProvider):
        def chat(self, *args, **kwargs):
            raise ProviderError("HTTP 404: model not found", transient=False)

    ctx = ToolContext(root=tmp_path, role="backend-engineer")
    result = Agent(config, DeadProvider(), ctx, "backend-engineer", Budget(max_turns=4)).run("go")
    assert not result.ok
    assert "provider error" in (result.error or "")
