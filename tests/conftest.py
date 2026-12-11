import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oat import log  # noqa: E402


@pytest.fixture(autouse=True)
def quiet_logs():
    log.set_quiet(True)
    yield
    log.set_quiet(False)


@pytest.fixture
def git_repo(tmp_path):
    """A real repository with one commit, so worktree and integration tests use real git."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")

    def run(*args: str) -> str:
        proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    run("init", "-b", "main")
    run("config", "user.name", "test")
    run("config", "user.email", "test@example.com")
    run("add", "-A")
    run("commit", "-m", "initial")
    return repo


@pytest.fixture
def run_git(git_repo):
    import subprocess

    def _run(*args: str, cwd=None) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=cwd or git_repo, capture_output=True, text=True, check=True
        )
        return proc.stdout.strip()

    return _run
