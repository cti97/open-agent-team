"""The agent loop: one role, one workspace, one assignment at a time."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import log
from .config import Config
from .providers import Provider, ProviderError, Response, ToolCall, parse_json_tool_calls
from .roles import SPECS, finishing_tool, prompt_for
from .tools import ToolContext, dispatch, summarize_args, tool_specs

TERMINAL_TOOLS = {"done", "submit_plan", "submit_verdict"}
MAX_TOOL_ERRORS = 8
MAX_GLITCH_RETRIES = 3


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    """Shared across the whole run so one runaway role cannot eat the budget alone."""

    max_turns: int = 400
    max_cost_usd: float | None = None
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    turns: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def spend_turn(self) -> None:
        self.turns += 1
        if self.turns > self.max_turns:
            raise BudgetExceeded(f"run budget exhausted: {self.max_turns} model turns used")

    def charge(self, usage: dict[str, int] | None) -> None:
        usage = usage or {}
        self.prompt_tokens += int(usage.get("prompt_tokens", 0))
        self.completion_tokens += int(usage.get("completion_tokens", 0))
        if self.max_cost_usd is not None and self.cost() > self.max_cost_usd:
            raise BudgetExceeded(
                f"estimated spend ${self.cost():.2f} exceeded max_cost_usd ${self.max_cost_usd:.2f}"
            )

    def cost(self) -> float:
        return (
            self.prompt_tokens * self.price_in_per_mtok
            + self.completion_tokens * self.price_out_per_mtok
        ) / 1_000_000

    def stats(self) -> dict[str, Any]:
        return {
            "turns": self.turns,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "estimated_cost_usd": round(self.cost(), 4),
        }


@dataclass
class AgentResult:
    role: str
    ok: bool
    summary: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    turns: int = 0
    tool_log: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    transcript: list[dict[str, Any]] = field(default_factory=list)

    @property
    def blockers(self) -> list[str]:
        raw = self.payload.get("blockers") or []
        return [str(item) for item in raw] if isinstance(raw, list) else [str(raw)]


class Agent:
    def __init__(
        self,
        config: Config,
        provider: Provider,
        ctx: ToolContext,
        role: str,
        budget: Budget,
        *,
        transcript_path: Path | None = None,
        json_mode: bool | None = None,
    ) -> None:
        if role not in SPECS:
            raise ValueError(f"unknown role: {role}")
        self.config = config
        self.provider = provider
        self.ctx = ctx
        self.role = role
        self.spec = SPECS[role]
        self.budget = budget
        self.transcript_path = transcript_path
        self.tools = tool_specs(role, list(self.spec.tools))
        self.tool_names = [t["function"]["name"] for t in self.tools]
        if json_mode is None:
            json_mode = config.provider.tool_mode == "json"
        self.json_mode = bool(json_mode)

    # -- prompt ----------------------------------------------------------- #
    def system_prompt(self, branch: str, start_sha: str) -> str:
        base = prompt_for(
            self.spec,
            finishing_tool=finishing_tool(self.role),
            json_mode=self.json_mode,
            tool_names=self.tool_names,
        )
        return (
            f"{base}\n"
            f"Workspace: {self.ctx.root}\n"
            f"Branch: {branch}\n"
            f"Starting commit: {start_sha}\n"
        )

    # -- loop ------------------------------------------------------------- #
    def run(self, task: str, *, branch: str = "", start_sha: str = "", max_turns: int | None = None,
            extra_context: str = "") -> AgentResult:
        limit = max_turns or self.config.role(self.role).max_turns
        role_cfg = self.config.role(self.role)
        model = role_cfg.resolved_model(self.config.provider)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt(branch, start_sha)},
            {"role": "user", "content": task + (f"\n\n{extra_context}" if extra_context else "")},
        ]
        result = AgentResult(role=self.role, ok=False)
        nudges = 0
        tool_errors = 0
        glitches = 0

        for turn in range(1, limit + 1):
            try:
                self.budget.spend_turn()
            except BudgetExceeded as exc:
                result.error = str(exc)
                break
            try:
                response = self.provider.chat(
                    messages,
                    tools=self.tools,
                    model=model,
                    temperature=role_cfg.temperature,
                    role=self.role,
                )
            except ProviderError as exc:
                # A local model that emits a truncated tool call makes the server return
                # 500. Re-asking with a nudge usually fixes it; failing the role does not.
                if getattr(exc, "transient", False) and glitches < MAX_GLITCH_RETRIES:
                    glitches += 1
                    log.warn(
                        f"provider glitch, re-asking the turn ({glitches}/{MAX_GLITCH_RETRIES}): "
                        f"{str(exc)[:160]}",
                        self.role,
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous response could not be parsed (malformed tool-call "
                                "JSON). Retry the same step and emit exactly one complete, valid tool "
                                "call. Keep arguments short: no trailing commas, no truncation."
                            ),
                        }
                    )
                    continue
                result.error = f"provider error: {exc}"
                log.error(str(exc)[:300], self.role)
                break

            result.turns = turn
            if not response.tool_calls and self.json_mode and (response.content or "").strip():
                parsed = parse_json_tool_calls(response.content)
                if parsed:
                    response.tool_calls = parsed
                    response.parsed_from_text = True
            try:
                self.budget.charge(response.usage)
            except BudgetExceeded as exc:
                result.error = str(exc)
                break

            if response.tool_calls:
                # Execute the work first; a terminal call in the same message must not
                # skip the edits that came with it.
                work_calls = [c for c in response.tool_calls if c.name not in TERMINAL_TOOLS]
                finishing = [c for c in response.tool_calls if c.name in TERMINAL_TOOLS]
                if work_calls:
                    messages = self._append_assistant(messages, response)
                    for call in work_calls:
                        outcome = dispatch(self.ctx, call.name, call.args)
                        tool_errors = tool_errors + 1 if outcome.is_error else 0
                        log.info(
                            f"{call.name} -> {('ERROR: ' if outcome.is_error else '')}"
                            f"{summarize_args(call.name, call.args, 90)}",
                            self.role,
                        )
                        result.tool_log.append(
                            {
                                "turn": turn,
                                "tool": call.name,
                                "args": summarize_args(call.name, call.args, 400),
                                "is_error": outcome.is_error,
                                "output_head": outcome.content[:400],
                            }
                        )
                        messages = self._append_tool_result(messages, call, outcome.content, response)
                        if tool_errors >= MAX_TOOL_ERRORS:
                            result.error = "aborted after repeated tool failures"
                            break
                    if result.error:
                        break
                if finishing:
                    call = finishing[-1]
                    result.payload = call.args or {}
                    result.summary = str(
                        result.payload.get("summary")
                        or result.payload.get("title")
                        or result.payload.get("verdict")
                        or ""
                    )
                    result.ok = True
                    log.info(f"finished: {result.summary[:160]}", self.role)
                    break
                continue

            # No tool calls: either the model finished in prose, or it needs a nudge.
            text = (response.content or "").strip()
            if text:
                messages.append({"role": "assistant", "content": text})
            if response.parsed_from_text and text:
                # JSON protocol answers that were not tool calls: nudge once, then accept.
                pass
            if nudges < 1 and turn < limit:
                nudges += 1
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"You replied without a tool call and without calling "
                            f"`{finishing_tool(self.role)}`. If the assignment is complete, call "
                            f"`{finishing_tool(self.role)}` now. Otherwise continue with a tool call."
                        ),
                    }
                )
                continue
            result.ok = True
            result.summary = text[:2000] or "(no summary returned)"
            break

        if not result.ok and not result.error:
            result.error = f"turn limit reached after {result.turns} turn(s)"
        result.transcript = messages
        self._save_transcript(result)
        return result

    # -- message plumbing -------------------------------------------------- #
    def _append_assistant(self, messages: list[dict[str, Any]], response: Response) -> list[dict[str, Any]]:
        if response.parsed_from_text:
            messages.append({"role": "assistant", "content": response.content})
            return messages
        calls = [
            {
                "id": call.id or f"call_{index}",
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.args, ensure_ascii=False)},
            }
            for index, call in enumerate(response.tool_calls)
        ]
        messages.append({"role": "assistant", "content": response.content or None, "tool_calls": calls})
        return messages

    def _append_tool_result(
        self, messages: list[dict[str, Any]], call: ToolCall, content: str, response: Response
    ) -> list[dict[str, Any]]:
        if response.parsed_from_text:
            messages.append({"role": "user", "content": f"TOOL RESULT ({call.name}):\n{content}"})
        else:
            messages.append({"role": "tool", "tool_call_id": call.id or call.name, "content": content})
        return self._shrink(messages)

    @staticmethod
    def _shrink(messages: list[dict[str, Any]], limit: int = 150_000) -> list[dict[str, Any]]:
        """Keep long local-model sessions inside a modest context window."""

        def size() -> int:
            return sum(len(str(m.get("content") or "")) for m in messages)

        if size() <= limit:
            return messages
        for message in messages[2:]:
            if size() <= limit:
                break
            content = message.get("content")
            if message.get("role") in ("tool", "user") and isinstance(content, str) and len(content) > 600:
                message["content"] = content[:300] + "\n... [trimmed to fit the context window]"
        return messages

    def _save_transcript(self, result: AgentResult) -> None:
        if not self.transcript_path:
            return
        try:
            self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
            self.transcript_path.write_text(
                json.dumps({"role": self.role, "result": {
                    "ok": result.ok, "summary": result.summary, "error": result.error,
                    "payload": result.payload, "turns": result.turns, "tool_log": result.tool_log,
                }, "messages": result.transcript}, indent=2, default=str),
                encoding="utf-8",
            )
        except OSError as exc:  # pragma: no cover - transcript is diagnostic only
            log.warn(f"could not write transcript: {exc}", self.role)
