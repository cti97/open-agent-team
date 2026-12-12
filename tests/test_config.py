import pytest

from oat.config import ConfigError, load_config


def write_config(tmp_path, text: str):
    (tmp_path / "oat.toml").write_text(text, encoding="utf-8")
    return tmp_path / "oat.toml"


def test_loads_defaults(tmp_path):
    write_config(tmp_path, """
[provider]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen3-coder:30b"

[project.checks]
test = ["pytest -q"]

[roles.architect]
model = "big-model"
max_turns = 12
""")
    config = load_config(root=tmp_path)
    assert config.provider.model == "qwen3-coder:30b"
    assert config.provider.tool_mode == "native"
    assert config.role("architect").model == "big-model"
    assert config.role("architect").max_turns == 12
    assert config.role("backend-engineer").resolved_model(config.provider) == "qwen3-coder:30b"
    assert config.all_checks() == ["pytest -q"]
    assert config.limits.max_repair_cycles == 2
    assert config.limits.parallel_workers == 3


def test_missing_file_is_actionable(tmp_path):
    with pytest.raises(ConfigError, match="oat init"):
        load_config(root=tmp_path)


def test_bad_tool_mode_rejected(tmp_path):
    write_config(tmp_path, """
[provider]
tool_mode = "telepathy"
""")
    with pytest.raises(ConfigError, match="tool_mode"):
        load_config(root=tmp_path)


def test_unknown_role_rejected(tmp_path):
    write_config(tmp_path, """
[roles.manager]
model = "x"
""")
    with pytest.raises(ConfigError, match="unknown role"):
        load_config(root=tmp_path)


def test_checks_accept_string_or_list(tmp_path):
    write_config(tmp_path, """
[project.checks]
build = "make"
test = ["pytest -q", "ruff check ."]
""")
    config = load_config(root=tmp_path)
    assert config.project.checks["build"] == ["make"]
    assert config.all_checks() == ["make", "pytest -q", "ruff check ."]


def test_queue_policy_labels_load(tmp_path):
    write_config(tmp_path, """
[queue]
priority_labels = ["ai-team/p0", "ai-team/p1"]
capability_prefix = "cap:"
""")
    config = load_config(root=tmp_path)
    assert config.queue.priority_labels == ["ai-team/p0", "ai-team/p1"]
    assert config.queue.capability_prefix == "cap:"


def test_empty_priority_label_is_rejected(tmp_path):
    write_config(tmp_path, """
[queue]
priority_labels = ["ai-team/p0", ""]
""")
    with pytest.raises(ConfigError, match="priority_labels"):
        load_config(root=tmp_path)


def test_empty_capability_prefix_is_rejected(tmp_path):
    write_config(tmp_path, """
[queue]
capability_prefix = ""
""")
    with pytest.raises(ConfigError, match="capability_prefix"):
        load_config(root=tmp_path)


def test_split_labels_load_and_must_differ_from_the_queue_label(tmp_path):
    write_config(tmp_path, """
[queue]
label = "ai-team"
split_label = "ai-team/split"
depends_on_prefix = "blocked-by:"
""")
    config = load_config(root=tmp_path)
    assert config.queue.split_label == "ai-team/split"
    assert config.queue.depends_on_prefix == "blocked-by:"

    write_config(tmp_path, """
[queue]
label = "ai-team"
split_label = "ai-team"
""")
    with pytest.raises(ConfigError, match="split_label"):
        load_config(root=tmp_path)


def test_api_key_defaults_for_local_endpoints(tmp_path):
    write_config(tmp_path, """
[provider]
base_url = "http://127.0.0.1:11434/v1"
""")
    config = load_config(root=tmp_path)
    assert config.provider.api_key() == "local"
    assert config.provider.endpoint().endswith("/chat/completions")


def test_remote_endpoint_uses_env(tmp_path, monkeypatch):
    write_config(tmp_path, """
[provider]
base_url = "https://openrouter.ai/api/v1"
api_key_env = "OAT_TEST_KEY"
""")
    monkeypatch.setenv("OAT_TEST_KEY", "secret-value")
    config = load_config(root=tmp_path)
    assert config.provider.api_key() == "secret-value"


def test_limits_and_project_overrides(tmp_path):
    write_config(tmp_path, """
[limits]
max_repair_cycles = 0
parallel_workers = 1
max_cost_usd = 2.5

[project]
base_branch = "develop"
branch_prefix = "agents"
""")
    config = load_config(root=tmp_path)
    assert config.limits.max_repair_cycles == 0
    assert config.limits.parallel_workers == 1
    assert config.limits.max_cost_usd == 2.5
    assert config.project.base_branch == "develop"
    assert config.project.branch_prefix == "agents"
