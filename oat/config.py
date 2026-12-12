"""Configuration: one `oat.toml` at the repository root, parsed with stdlib tomllib.

No third-party dependencies, so `python -m oat` works in a bare checkout.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ROLES

CONFIG_FILENAME = "oat.toml"

DEFAULT_TURNS = {
    "architect": 40,
    "backend-engineer": 50,
    "frontend-engineer": 50,
    "test-engineer": 40,
    "code-reviewer": 26,
    "release-engineer": 30,
}

#: Local runtimes accept any bearer token; real hosted endpoints need the env var set.
LOCAL_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "host.docker.internal", "::1")


class ConfigError(ValueError):
    pass


@dataclass
class ProviderConfig:
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen3-coder:30b"
    api_key_env: str | None = None
    tool_mode: str = "native"  # native | json | auto
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout_s: int = 900
    headers: dict[str, str] = field(default_factory=dict)
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0

    def api_key(self) -> str:
        override = os.environ.get("OAT_API_KEY")
        if override:
            return override
        if self.api_key_env:
            value = os.environ.get(self.api_key_env)
            if value:
                return value
        if any(host in self.base_url for host in LOCAL_HOSTS):
            return "local"
        return os.environ.get("OPENAI_API_KEY", "")

    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"


@dataclass
class RoleConfig:
    name: str
    model: str | None = None
    max_turns: int = 30
    temperature: float | None = None

    def resolved_model(self, provider: ProviderConfig) -> str:
        return self.model or provider.model


@dataclass
class Limits:
    max_repair_cycles: int = 2
    max_total_turns: int = 400
    bash_timeout_s: int = 600
    parallel_workers: int = 3
    max_cost_usd: float | None = None


@dataclass
class QueueConfig:
    label: str = "ai-team"
    escalated_label: str = "ai-team/escalated"
    max_attempts: int = 3
    claim_ttl_minutes: int = 120
    max_feedback_per_run: int = 3
    #: Highest first. An issue carrying the first label wins; unlabelled goes last.
    priority_labels: list[str] = field(default_factory=list)
    #: A label with this prefix names a capability the worker must declare.
    capability_prefix: str = "capability:"
    #: A label with this prefix names an issue that must close before this one may run.
    depends_on_prefix: str = "depends-on:"
    #: The umbrella label `oat split` puts on the parent issue; it is never handed out.
    split_label: str = "ai-team/split"


@dataclass
class ProjectConfig:
    base_branch: str = "main"
    branch_prefix: str = "ai-team"
    worktree_dir: str = ".agent/worktrees"
    state_dir: str = ".agent/state"
    prompt_dir: str = ".agent/prompts"
    checks: dict[str, list[str]] = field(default_factory=dict)
    issue_source: str = "gh"  # gh | file


@dataclass
class Config:
    provider: ProviderConfig = field(default_factory=ProviderConfig)
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    limits: Limits = field(default_factory=Limits)
    project: ProjectConfig = field(default_factory=ProjectConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    root: Path = field(default_factory=Path.cwd)
    mock_script: Path | None = None

    def role(self, name: str) -> RoleConfig:
        if name not in self.roles:
            self.roles[name] = RoleConfig(name=name, max_turns=DEFAULT_TURNS.get(name, 30))
        return self.roles[name]

    def all_checks(self) -> list[str]:
        commands: list[str] = []
        for group in ("setup", "build", "lint", "test"):
            commands.extend(self.project.checks.get(group, []))
        return commands


def _as_str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise ConfigError(f"{where} must be a string or a list of strings")


def load_config(path: str | Path | None = None, root: Path | None = None) -> Config:
    root = Path(root or Path.cwd()).resolve()
    cfg_path = Path(path) if path else root / CONFIG_FILENAME
    if not cfg_path.exists():
        raise ConfigError(
            f"no {CONFIG_FILENAME} found at {cfg_path}. Run `oat init` to write one."
        )
    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - error path
        raise ConfigError(f"{cfg_path}: {exc}") from exc

    provider = ProviderConfig()
    for key, value in (raw.get("provider") or {}).items():
        if key == "headers":
            provider.headers = {str(k): str(v) for k, v in (value or {}).items()}
        elif hasattr(provider, key):
            setattr(provider, key, value)

    if provider.tool_mode not in ("native", "json", "auto"):
        raise ConfigError("provider.tool_mode must be one of: native, json, auto")

    roles: dict[str, RoleConfig] = {}
    for name in ROLES:
        roles[name] = RoleConfig(name=name, max_turns=DEFAULT_TURNS[name])
    for name, table in (raw.get("roles") or {}).items():
        if name not in ROLES:
            raise ConfigError(f"unknown role in [roles.{name}]; expected one of {', '.join(ROLES)}")
        role = roles[name]
        if "model" in table:
            role.model = table["model"]
        if "max_turns" in table:
            role.max_turns = int(table["max_turns"])
        if "temperature" in table:
            role.temperature = float(table["temperature"])

    limits = Limits()
    for key, value in (raw.get("limits") or {}).items():
        if hasattr(limits, key):
            setattr(limits, key, value)

    project = ProjectConfig()
    for key, value in (raw.get("project") or {}).items():
        if key == "checks":
            project.checks = {str(k): _as_str_list(v, f"project.checks.{k}") for k, v in value.items()}
        elif hasattr(project, key):
            setattr(project, key, value)

    queue = QueueConfig()
    for key, value in (raw.get("queue") or {}).items():
        if key == "priority_labels":
            queue.priority_labels = _as_str_list(value, "queue.priority_labels")
        elif key in ("capability_prefix", "depends_on_prefix", "split_label"):
            setattr(queue, key, str(value))
        elif hasattr(queue, key):
            setattr(queue, key, value)
    if queue.max_attempts < 1:
        raise ConfigError("queue.max_attempts must be at least 1")
    if any(not label.strip() for label in queue.priority_labels):
        raise ConfigError("queue.priority_labels must not contain an empty label")
    if not queue.capability_prefix.strip():
        raise ConfigError("queue.capability_prefix must not be empty")
    if not queue.depends_on_prefix.strip():
        raise ConfigError("queue.depends_on_prefix must not be empty")
    if not queue.split_label.strip():
        raise ConfigError("queue.split_label must not be empty")
    if queue.split_label == queue.label:
        raise ConfigError("queue.split_label must differ from queue.label")

    # Environment overrides keep one oat.toml portable across a laptop, a GPU box
    # and CI (the workflows set these instead of rewriting the file).
    for env_key, attribute in (("OAT_BASE_URL", "base_url"), ("OAT_MODEL", "model"),
                               ("OAT_TOOL_MODE", "tool_mode")):
        value = os.environ.get(env_key)
        if value:
            setattr(provider, attribute, value)
    if provider.tool_mode not in ("native", "json", "auto"):
        raise ConfigError(f"tool_mode from OAT_TOOL_MODE is invalid: {provider.tool_mode}")

    mock = raw.get("mock") or {}
    mock_script = None
    if mock.get("script"):
        mock_script = (root / str(mock["script"])).resolve()

    return Config(
        provider=provider,
        roles=roles,
        limits=limits,
        project=project,
        queue=queue,
        root=root,
        mock_script=mock_script,
    )


DEFAULT_CONFIG = """\
# open-agent-team configuration. Every model call goes to an OpenAI-compatible
# endpoint, so open-weight models work through Ollama, vLLM, llama.cpp, LM Studio,
# or a hosted provider. Nothing here is tied to a specific vendor.

[provider]
base_url = "http://127.0.0.1:11434/v1"   # ollama; vLLM: http://127.0.0.1:8000/v1
model = "qwen3-coder:30b"                # any tool-calling model your endpoint serves
api_key_env = ""                          # e.g. "OPENROUTER_API_KEY"; empty for local
tool_mode = "native"                      # native | json | auto
# OAT_BASE_URL, OAT_MODEL, OAT_TOOL_MODE and OAT_API_KEY override these at runtime.
temperature = 0.2
max_tokens = 8192
timeout_s = 900

# Optional: estimate spend for hosted open-weight endpoints.
# price_in_per_mtok = 0.20
# price_out_per_mtok = 0.80

# Per-role models. Delete a line to inherit [provider].model.
[roles.architect]
max_turns = 40

[roles.backend-engineer]
max_turns = 50

[roles.frontend-engineer]
max_turns = 50

[roles.test-engineer]
max_turns = 40

[roles.code-reviewer]
max_turns = 26

[roles.release-engineer]
max_turns = 30

[limits]
max_repair_cycles = 2
max_total_turns = 400
bash_timeout_s = 600
parallel_workers = 3
# max_cost_usd = 5.0

[project]
base_branch = "main"
branch_prefix = "ai-team"
worktree_dir = ".agent/worktrees"
state_dir = ".agent/state"

# The queue: which issues the fleet may pick up, and how often it may fail.
[queue]
label = "ai-team"                 # open issues with this label are in the queue
escalated_label = "ai-team/escalated"
max_attempts = 3                  # failed runs before an issue is escalated to a human
claim_ttl_minutes = 120           # a claim older than this is reported as stale
max_feedback_per_run = 3          # follow-up issues filed from one run's limitations
# Priority is the order of this list: the first label wins, an unlabelled issue goes last.
# priority_labels = ["ai-team/p0", "ai-team/p1", "ai-team/p2"]
# An issue with this label prefix only goes to a worker that declares the same capability
# (`oat run --next --capability python`, or OAT_CAPABILITIES=python,docker).
# capability_prefix = "capability:"
# `oat split` labels a part with the parts it waits for, and the umbrella with split_label.
# depends_on_prefix = "depends-on:"
# split_label = "ai-team/split"

# Commands the verifier runs on the integrated commit. These are the checks the
# team is accountable for; the Test Engineer also exercises the acceptance criteria.
[project.checks]
setup = []
build = []
lint = []
test = ["pytest -q"]
"""
