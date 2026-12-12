"""`oat demo`: a real end-to-end run with a scripted model, no GPU required.

It builds a throwaway repository with one failing test, a bare origin remote and
a stub `gh`, then runs the full pipeline: contract → two parallel worktrees →
integration → checks → review → draft PR. Everything except the model is real.
"""

from __future__ import annotations

import json
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from . import log
from .config import load_config
from .pipeline import Pipeline, RunOptions, RunReport
from .providers import MockProvider

DEMO_CONFIG = """\
[provider]
base_url = "http://127.0.0.1:11434/v1"
model = "scripted-demo"
tool_mode = "native"
temperature = 0.0
max_tokens = 4096

[limits]
max_repair_cycles = 1
max_total_turns = 60
parallel_workers = 2

[project]
base_branch = "main"
issue_source = "file"

[project.checks]
test = ["__PYTEST__"]

[mock]
script = ".agent/mock-script.json"
"""

CALC_BROKEN = '''\
"""Tiny calculator used by the open-agent-team demo."""


def add(a, b):
    return a + b


def divide(a, b):
    if b == 0:
        raise ValueError("cannot divide by zero")
    return a / b
'''

CALC_FIXED = '''\
"""Tiny calculator used by the open-agent-team demo."""


def add(a, b):
    return a + b


def divide(a, b):
    if b == 0:
        raise ValueError("cannot divide by zero")
    return a / b


def multiply(a, b):
    """Return the product of two numbers.

    Raises:
        TypeError: if either argument is not an int or float.
    """
    for value in (a, b):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise TypeError("multiply() accepts numbers only")
    return a * b
'''

TEST_BROKEN = '''\
import pytest

from app.calc import add, divide


def test_add():
    assert add(2, 3) == 5


def test_divide_by_zero():
    with pytest.raises(ValueError):
        divide(1, 0)
'''

TEST_FIXED = '''\
import pytest

from app.calc import add, divide, multiply


def test_add():
    assert add(2, 3) == 5


def test_divide_by_zero():
    with pytest.raises(ValueError):
        divide(1, 0)


def test_multiply_numbers():
    assert multiply(6, 7) == 42
    assert multiply(-2, 3.5) == -7.0


def test_multiply_rejects_strings():
    with pytest.raises(TypeError):
        multiply("6", 7)
'''

ISSUE = """\
# Add multiply() with input validation

`app/calc.py` has `add` and `divide` but no multiplication. Callers are working
around it with `a / (1 / b)`, which loses precision.

## What we want

- `multiply(a, b)` in `app/calc.py` returns `a * b`.
- Non-numeric input raises `TypeError` instead of returning garbage.
- Tests covering the happy path and the rejection path.

## Acceptance criteria

- `multiply(6, 7) == 42` and `multiply(-2, 3.5) == -7.0`
- `multiply("6", 7)` raises `TypeError`
- the whole test suite passes
"""

_PY = shlex.quote(sys.executable)

MOCK_SCRIPT = {
    "architect": [
        {
            "content": "",
            "tool_calls": [
                {"name": "list_dir", "args": {"path": "."}},
                {"name": "read_file", "args": {"path": "app/calc.py"}},
                {
                    "name": "submit_plan",
                    "args": {
                        "issue": 1,
                        "title": "Add multiply() with input validation",
                        "summary": "Add a validated multiply() to app/calc.py and cover it with tests.",
                        "acceptance_criteria": [
                            "multiply(6, 7) == 42 and multiply(-2, 3.5) == -7.0",
                            "multiply('6', 7) raises TypeError",
                            "the whole test suite passes",
                        ],
                        "shared_contracts": [
                            "multiply(a, b) is exported from app.calc and raises TypeError on non-numeric input",
                        ],
                        "tasks": [
                            {
                                "id": "T1",
                                "role": "backend-engineer",
                                "title": "Implement multiply() with type validation",
                                "brief": "Add multiply(a, b) to app/calc.py. Reject bools and non-numbers with TypeError.",
                                "files": ["app/calc.py"],
                                "depends_on": [],
                                "checks": ["python -m pytest -q tests/test_calc.py"],
                            },
                            {
                                "id": "T2",
                                "role": "test-engineer",
                                "title": "Cover multiply() behaviour",
                                "brief": "Add tests for the happy path and TypeError rejection.",
                                "files": ["tests/test_calc.py"],
                                "depends_on": [],
                                "checks": ["python -m pytest -q"],
                            },
                        ],
                        "open_questions": [],
                        "holdouts": [
                            {
                                "id": "H1",
                                "name": "multiply returns the product for ints and floats",
                                "command": f'{_PY} -c "from app.calc import multiply; assert multiply(6, 7) == 42; assert multiply(-2, 3.5) == -7.0"',
                                "expect_exit": 0,
                            },
                            {
                                "id": "H2",
                                "name": "multiply rejects non-numeric input",
                                "command": (
                                    f'{_PY} -c "from app.calc import multiply\n'
                                    "import sys\n"
                                    "try:\n"
                                    "    multiply('6', 7)\n"
                                    "except TypeError:\n"
                                    "    sys.exit(0)\n"
                                    'sys.exit(1)"'
                                ),
                                "expect_exit": 0,
                            },
                            {
                                "id": "H3",
                                "name": "the repository test suite passes",
                                "command": f"{_PY} -m pytest -q",
                                "expect_exit": 0,
                            },
                        ],
                    },
                },
            ],
        }
    ],
    "backend-engineer": [
        {
            "content": "",
            "tool_calls": [
                {"name": "read_file", "args": {"path": "app/calc.py"}},
                {"name": "write_file", "args": {"path": "app/calc.py", "content": CALC_FIXED}},
                {"name": "bash", "args": {"command": "python -m pytest -q"}},
                {
                    "name": "done",
                    "args": {
                        "summary": "Added multiply() with TypeError validation for non-numeric input.",
                        "checks": [{"command": "python -m pytest -q", "exit_code": 1}],
                        "blockers": ["the new multiply tests do not exist yet (T2 owns them)"],
                    },
                },
            ],
        }
    ],
    "test-engineer": [
        {
            "content": "",
            "tool_calls": [
                {"name": "read_file", "args": {"path": "tests/test_calc.py"}},
                {"name": "write_file", "args": {"path": "tests/test_calc.py", "content": TEST_FIXED}},
                {"name": "bash", "args": {"command": "python -m pytest -q"}},
                {
                    "name": "done",
                    "args": {
                        "summary": "Added multiply() coverage: happy path and TypeError rejection.",
                        "checks": [{"command": "python -m pytest -q", "exit_code": 0}],
                    },
                },
            ],
        },
        {
            "content": "",
            "tool_calls": [
                {"name": "bash", "args": {"command": "python -m pytest -q"}},
                {
                    "name": "done",
                    "args": {
                        "summary": "All acceptance criteria hold: multiply(6,7)==42, multiply(-2,3.5)==-7.0, "
                                   "multiply('6',7) raises TypeError, suite passes.",
                        "checks": [{"command": "python -m pytest -q", "exit_code": 0}],
                    },
                },
            ],
        },
    ],
    "code-reviewer": [
        {
            "content": "",
            "tool_calls": [
                {"name": "diff", "args": {"base": "HEAD~1"}},
                {
                    "name": "submit_verdict",
                    "args": {
                        "verdict": "PASS",
                        "summary": "multiply() is validated, tested and matches the contract; no regressions found.",
                        "findings": [],
                    },
                },
            ],
        }
    ],
}

GH_STUB = '''#!/usr/bin/env python3
"""Minimal stand-in for the gh CLI, used by `oat demo` and the e2e tests.

Anything a test needs to configure lives next to this file:
  gh-pr-view.json   what `gh pr view` answers (default: an open draft PR)
  gh-issues.json    what `gh issue list` answers (default: nothing)
"""
import json
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]

def head_sha(branch):
    try:
        return subprocess.run(["git", "rev-parse", branch], capture_output=True, text=True).stdout.strip()
    except Exception:
        return ""

here = Path(__file__).with_name("gh-calls.json")
calls = json.loads(here.read_text()) if here.exists() else []
calls.append(args)
here.write_text(json.dumps(calls, indent=2))

sibling = Path(__file__).parent

if args[:2] == ["pr", "list"]:
    print("[]")
elif args[:2] == ["pr", "create"]:
    print("https://github.com/demo/open-agent-team-demo/pull/1")
elif args[:2] == ["pr", "view"]:
    configured = sibling / "gh-pr-view.json"
    if configured.exists():
        print(configured.read_text())
    else:
        branch = args[2]
        print(json.dumps({
            "url": "https://github.com/demo/open-agent-team-demo/pull/1",
            "isDraft": True,
            "baseRefName": "main",
            "headRefName": branch,
            "headRefOid": head_sha(branch),
        }))
elif args[:2] == ["issue", "list"]:
    configured = sibling / "gh-issues.json"
    print(configured.read_text() if configured.exists() else "[]")
elif args[:2] == ["issue", "view"]:
    configured = sibling / "gh-issue-view.json"
    print(configured.read_text() if configured.exists() else "{}")
elif args[:2] == ["issue", "create"]:
    created = len([c for c in calls if c[:2] == ["issue", "create"]])
    print(f"https://github.com/demo/demo/issues/{created}")
elif args[:2] == ["issue", "edit"]:
    print("")
sys.exit(0)
'''


def build_demo_repo(target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    (target / "app").mkdir(exist_ok=True)
    (target / "tests").mkdir(exist_ok=True)
    (target / ".agent").mkdir(exist_ok=True)
    (target / "docs" / "work-items").mkdir(parents=True, exist_ok=True)

    (target / "app" / "__init__.py").write_text("", encoding="utf-8")
    (target / "app" / "calc.py").write_text(CALC_BROKEN, encoding="utf-8")
    (target / "tests" / "test_calc.py").write_text(TEST_BROKEN, encoding="utf-8")
    (target / "conftest.py").write_text("", encoding="utf-8")
    (target / "README.md").write_text(
        "# Demo calculator\n\nRun the tests with `python -m pytest -q`.\n", encoding="utf-8"
    )
    pytest_cmd = f"{shlex.quote(sys.executable)} -m pytest -q"
    (target / "oat.toml").write_text(DEMO_CONFIG.replace("__PYTEST__", pytest_cmd), encoding="utf-8")
    script = json.dumps(MOCK_SCRIPT, indent=2).replace("__PY__", shlex.quote(sys.executable))
    (target / ".agent" / "mock-script.json").write_text(script, encoding="utf-8")
    (target / "docs" / "work-items" / "issue-1.request.md").write_text(ISSUE, encoding="utf-8")
    (target / ".gitignore").write_text(".agent/\n__pycache__/\n.pytest_cache/\n", encoding="utf-8")

    def run(*args: str) -> None:
        subprocess.run(["git", *args], cwd=str(target), check=True, capture_output=True, text=True)

    run("init", "-b", "main")
    run("config", "user.name", "demo")
    run("config", "user.email", "demo@example.com")
    run("add", "-A")
    run("commit", "-m", "demo: baseline calculator without multiply()")
    return target


def make_origin(repo: Path, bare: Path) -> None:
    if bare.exists():
        shutil.rmtree(bare)
    bare.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)


def write_gh_stub(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / "gh"
    stub.write_text(GH_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return stub


def run_demo(directory: str | Path | None = None, *, keep: bool = True) -> tuple[RunReport, Path]:
    base = Path(directory) if directory else Path(tempfile.mkdtemp(prefix="oat-demo-"))
    repo = base / "repo"
    if repo.exists():
        shutil.rmtree(repo)
    origin = base / "origin.git"
    if origin.exists():
        shutil.rmtree(origin)
    log.phase("demo", f"building sample repository in {repo}")
    build_demo_repo(repo)
    make_origin(repo, base / "origin.git")
    stub = write_gh_stub(base / "bin")

    config = load_config(repo / "oat.toml", root=repo)
    provider = MockProvider.from_file(str(config.mock_script))
    pipeline = Pipeline(
        config,
        provider,
        RunOptions(issue=1, yes=True, publish=True, base="main"),
        gh=str(stub),
    )
    report = pipeline.run()
    return report, base
