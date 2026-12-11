import json

import pytest

from oat.config import ProviderConfig
from oat.providers import (
    MockProvider,
    OpenAICompatProvider,
    extract_json_object,
    parse_json_tool_calls,
)


def test_parse_json_tool_call_block():
    text = 'Ready.\n```json\n{"tool": "read_file", "args": {"path": "app.py"}}\n```'
    calls = parse_json_tool_calls(text)
    assert len(calls) == 1
    assert calls[0].name == "read_file"
    assert calls[0].args == {"path": "app.py"}


def test_parse_accepts_model_aliases():
    text = '```\n{"name": "bash", "arguments": "{\\"command\\": \\"pytest -q\\"}"}\n```'
    calls = parse_json_tool_calls(text)
    assert calls[0].name == "bash"
    assert calls[0].args == {"command": "pytest -q"}


def test_parse_tool_calls_array_and_prose_noise():
    text = (
        "I'll do two things.\n"
        "```json\n"
        '{"tool_calls": [{"tool": "list_dir", "args": {}}, {"tool": "done", "args": {"summary": "ok"}}]}'
        "\n```\nThanks."
    )
    calls = parse_json_tool_calls(text)
    assert [c.name for c in calls] == ["list_dir", "done"]


def test_parse_ignores_invalid_json():
    assert parse_json_tool_calls("```json\n{not json}\n```") == []
    assert parse_json_tool_calls("just prose") == []


def test_extract_json_object_prefers_last_block():
    text = '```json\n{"verdict": "PASS"}\n```\nand then\n```json\n{"verdict": "CHANGES_REQUESTED"}\n```'
    assert extract_json_object(text) == {"verdict": "CHANGES_REQUESTED"}


def test_provider_parses_native_tool_calls(monkeypatch):
    provider = OpenAICompatProvider(ProviderConfig(), retries=1)
    reply = {
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "write_file", "arguments": '{"path": "a.py", "content": "x"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    monkeypatch.setattr(provider, "_post", lambda _payload: reply)
    response = provider.chat([{"role": "user", "content": "go"}], tools=[{"type": "function"}])
    assert response.parsed_from_text is False
    assert response.tool_calls[0].name == "write_file"
    assert response.tool_calls[0].args["path"] == "a.py"
    assert response.usage == {"prompt_tokens": 11, "completion_tokens": 7}


def test_provider_parses_json_protocol_in_auto_mode(monkeypatch):
    provider = OpenAICompatProvider(ProviderConfig(tool_mode="auto"), retries=1)
    reply = {
        "choices": [
            {"message": {"content": '```json\n{"tool": "list_dir", "args": {}}\n```'}, "finish_reason": "stop"}
        ]
    }
    monkeypatch.setattr(provider, "_post", lambda _payload: reply)
    response = provider.chat([{"role": "user", "content": "go"}], tools=[{"type": "function"}])
    assert response.parsed_from_text is True
    assert response.tool_calls[0].name == "list_dir"


def test_provider_does_not_send_tools_in_json_mode(monkeypatch):
    provider = OpenAICompatProvider(ProviderConfig(tool_mode="json"), retries=1)
    captured = {}

    def fake_post(payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}

    monkeypatch.setattr(provider, "_post", fake_post)
    provider.chat([{"role": "user", "content": "go"}], tools=[{"type": "function"}])
    assert "tools" not in captured


def test_provider_raises_on_empty_choices(monkeypatch):
    from oat.providers import ProviderError

    provider = OpenAICompatProvider(ProviderConfig(), retries=1)
    monkeypatch.setattr(provider, "_post", lambda payload: {"choices": []})
    with pytest.raises(ProviderError):
        provider.chat([{"role": "user", "content": "go"}])


def test_mock_provider_replays_per_role_and_records_calls():
    provider = MockProvider(
        {
            "backend-engineer": [
                {"tool_calls": [{"name": "read_file", "args": {"path": "a.py"}}]},
                {"content": "done", "tool_calls": [{"name": "done", "args": {"summary": "ok"}}]},
            ]
        }
    )
    first = provider.chat([], role="backend-engineer")
    second = provider.chat([], role="backend-engineer")
    third = provider.chat([], role="backend-engineer")
    assert first.tool_calls[0].name == "read_file"
    assert second.tool_calls[0].name == "done"
    assert third.tool_calls[0].name == "done"  # script exhausted, still terminal
    assert len(provider.calls) == 3


def test_mock_provider_from_file(tmp_path):
    path = tmp_path / "script.json"
    path.write_text(json.dumps({"architect": [{"content": "hi"}]}), encoding="utf-8")
    provider = MockProvider.from_file(str(path))
    assert provider.chat([], role="architect").content == "hi"
