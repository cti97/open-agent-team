"""Model providers: one OpenAI-compatible client, plus a scripted mock for tests.

Every hosted or local open-weight server speaks this shape now, so a single
client covers Ollama, vLLM, llama.cpp's server, LM Studio, TGI, SGLang,
OpenRouter, Together, DeepInfra and friends.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import ProviderConfig


class ProviderError(RuntimeError):
    """Raised when the endpoint cannot serve the request (after HTTP retries).

    `transient` marks failures worth re-asking with a different prompt: rate
    limits, 5xx, and the very common "error parsing tool call" that local servers
    return when the model emits truncated JSON for its own tool call.
    """

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


@dataclass
class ToolCall:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    id: str = ""


@dataclass
class Response:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str = ""
    parsed_from_text: bool = False


class Provider(Protocol):
    name: str

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        role: str | None = None,
    ) -> Response: ...


# --------------------------------------------------------------------------- #
# JSON-in-text protocol
# --------------------------------------------------------------------------- #

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def _candidate_json_blobs(text: str) -> list[str]:
    blobs = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        blobs.append(stripped)
    return blobs


def parse_json_tool_calls(text: str) -> list[ToolCall]:
    """Read tool calls out of an assistant message for models without native tools.

    Accepts ``{"tool": "read_file", "args": {...}}`` and the common aliases
    models produce on their own (``name``/``arguments``/``input``).
    """
    calls: list[ToolCall] = []
    for blob in _candidate_json_blobs(text):
        try:
            data = json.loads(blob, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        items = data.get("tool_calls") if isinstance(data, dict) and "tool_calls" in data else [data]
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("tool") or item.get("name") or item.get("function", {}).get("name")
            if not isinstance(name, str):
                continue
            args = (
                item.get("args")
                or item.get("arguments")
                or item.get("input")
                or item.get("parameters")
                or item.get("function", {}).get("arguments")
                or {}
            )
            if isinstance(args, str):
                try:
                    args = json.loads(args, strict=False)
                except (json.JSONDecodeError, ValueError):
                    args = {}
            calls.append(ToolCall(name=name.strip(), args=args if isinstance(args, dict) else {}))
    return calls


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Pull the last JSON object out of a message (used for verdicts and plans)."""
    for blob in reversed(_candidate_json_blobs(text)):
        try:
            data = json.loads(blob, strict=False)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


# --------------------------------------------------------------------------- #
# OpenAI-compatible HTTP provider
# --------------------------------------------------------------------------- #


class OpenAICompatProvider:
    name = "openai-compatible"

    def __init__(self, config: ProviderConfig, retries: int = 3) -> None:
        self.config = config
        self.retries = retries
        self.calls = 0

    # -- wire ------------------------------------------------------------- #
    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **self.config.headers,
        }
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"

        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            request = urllib.request.Request(
                self.config.endpoint(), data=body, headers=headers, method="POST"
            )
            try:
                with urllib.request.urlopen(request, timeout=self.config.timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:800]
                retryable = exc.code in (408, 409, 429) or exc.code >= 500
                last_error = ProviderError(
                    f"HTTP {exc.code} from {self.config.endpoint()}: {detail}", transient=retryable
                )
                if retryable:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                raise last_error from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = ProviderError(
                    f"{type(exc).__name__} calling {self.config.endpoint()}: {exc}", transient=True
                )
                time.sleep(min(2 ** attempt, 20))
        raise last_error or ProviderError("provider call failed")

    # -- protocol --------------------------------------------------------- #
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        role: str | None = None,
    ) -> Response:
        mode = self.config.tool_mode
        send_tools = bool(tools) and mode in ("native", "auto")

        payload: dict[str, Any] = {
            "model": model or self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if send_tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        self.calls += 1
        data = self._post(payload)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"no choices in response: {json.dumps(data)[:500]}")
        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        if isinstance(content, list):  # some servers stream content parts even when asked not to
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))

        calls: list[ToolCall] = []
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            raw_args = fn.get("arguments") or {}
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args, strict=False)
                except (json.JSONDecodeError, ValueError):
                    raw_args = {}
            calls.append(
                ToolCall(name=str(fn.get("name", "")), args=raw_args if isinstance(raw_args, dict) else {},
                         id=str(call.get("id", "")))
            )

        if not calls and tools and mode in ("json", "auto"):
            calls = parse_json_tool_calls(content)
            parsed_from_text = bool(calls)
        else:
            parsed_from_text = False

        usage = data.get("usage") or {}
        return Response(
            content=content,
            tool_calls=[c for c in calls if c.name],
            usage={
                "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                "completion_tokens": int(usage.get("completion_tokens", 0)),
            },
            finish_reason=str(choices[0].get("finish_reason", "")),
            parsed_from_text=parsed_from_text,
        )

    def list_models(self) -> list[str]:
        url = self.config.base_url.rstrip("/") + "/models"
        headers = {}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return [item.get("id", "") for item in data.get("data", []) if item.get("id")]


# --------------------------------------------------------------------------- #
# Scripted provider (tests, demos, dry runs)
# --------------------------------------------------------------------------- #


class MockProvider:
    """Replays a script of assistant turns, keyed by role.

    Script shape (JSON file or dict)::

        {"backend-engineer": [{"content": "...", "tool_calls": [{"name": "write_file",
                                                                 "args": {...}}]}, ...]}

    Calls are recorded so tests can assert what the team asked for.
    """

    name = "mock"

    def __init__(self, script: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.script = script or {}
        self._cursor: dict[str, int] = {}
        self.calls: list[dict[str, Any]] = []

    @classmethod
    def from_file(cls, path: str) -> "MockProvider":
        with open(path, encoding="utf-8") as handle:
            return cls(json.load(handle))

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        role: str | None = None,
    ) -> Response:
        role = role or "unknown"
        self.calls.append({"role": role, "model": model, "messages": len(messages)})
        turns = self.script.get(role, [])
        index = self._cursor.get(role, 0)
        self._cursor[role] = index + 1
        if index >= len(turns):
            return Response(
                content="",
                tool_calls=[ToolCall(name="done", args={"summary": "script exhausted"})],
            )
        turn = turns[index]
        calls = [
            ToolCall(name=c.get("name", ""), args=c.get("args") or {}, id=c.get("id", ""))
            for c in turn.get("tool_calls") or []
        ]
        return Response(
            content=turn.get("content") or "",
            tool_calls=[c for c in calls if c.name],
            usage={"prompt_tokens": 0, "completion_tokens": 0},
        )


def build_provider(config) -> Provider:
    """Return the provider a run should use (mock when `[mock] script` is configured)."""
    if getattr(config, "mock_script", None):
        return MockProvider.from_file(str(config.mock_script))
    return OpenAICompatProvider(config.provider)
