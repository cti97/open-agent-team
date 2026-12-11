"""Checkpoints: what a run has finished, persisted so a rerun can resume.

State is stored locally under `.agent/state/` and can be pushed to the remote as
its own ref (`refs/heads/ai-team/state/issue-N`) built with git plumbing, so
recovery never depends on a runner's disk and never mixes metadata into the
verified code.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PHASES = ("start", "contract", "approved", "build", "integrated", "verified", "delivered")


@dataclass
class Checkpoint:
    issue: int
    phase: str = "start"
    base_branch: str = "main"
    integration_branch: str = ""
    base_sha: str = ""
    contract_path: str = ""
    batch_start_sha: str = ""
    candidate_sha: str = ""
    repair_cycle: int = 0
    approved: bool = False
    workers: dict[str, str] = field(default_factory=dict)
    integration: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    verdict: dict[str, Any] = field(default_factory=dict)
    delivery: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z"))

    def advance(self, phase: str, **extra: Any) -> None:
        self.phase = phase
        self.updated_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        for key, value in extra.items():
            setattr(self, key, value)
        self.history.append({"phase": phase, "at": self.updated_at})

    def reached(self, phase: str) -> bool:
        try:
            return PHASES.index(self.phase) >= PHASES.index(phase)
        except ValueError:  # pragma: no cover
            return False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StateStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, issue: int) -> Path:
        return self.directory / f"issue-{issue}" / "checkpoint.json"

    def save(self, checkpoint: Checkpoint) -> Path:
        path = self.path(checkpoint.issue)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(checkpoint.to_dict(), indent=2), encoding="utf-8")
        return path

    def load(self, issue: int) -> Checkpoint | None:
        path = self.path(issue)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        known = set(Checkpoint.__dataclass_fields__)
        return Checkpoint(**{key: value for key, value in data.items() if key in known})

    def transcript_dir(self, issue: int) -> Path:
        directory = self.directory / f"issue-{issue}" / "transcripts"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def artifact(self, issue: int, name: str) -> Path:
        directory = self.directory / f"issue-{issue}"
        directory.mkdir(parents=True, exist_ok=True)
        return directory / name


def state_ref(prefix: str, issue: int) -> str:
    return f"refs/heads/{prefix}/state/issue-{issue}"


def push_checkpoint(repo: Path, checkpoint: Checkpoint, ref: str, remote: str = "origin") -> tuple[bool, str]:
    """Build a one-file commit with plumbing and push it to its own ref."""
    payload = json.dumps(checkpoint.to_dict(), indent=2).encode("utf-8")
    scratch = repo / ".agent" / "state" / f"issue-{checkpoint.issue}"
    scratch.mkdir(parents=True, exist_ok=True)
    file_path = scratch / "checkpoint.json"
    file_path.write_bytes(payload)

    def run(args: list[str], stdin: str | None = None) -> str:
        proc = subprocess.run(args, cwd=str(repo), capture_output=True, text=True,
                              input=stdin, timeout=120, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"{args} failed")
        return proc.stdout.strip()

    try:
        blob = run(["git", "hash-object", "-w", str(file_path)])
        tree = run(["git", "mktree"], stdin=f"100644 blob {blob}\tcheckpoint.json\n")
        commit = run(["git", "commit-tree", tree, "-m",
                      f"state: issue {checkpoint.issue} at {checkpoint.phase}"])
        run(["git", "push", remote, f"+{commit}:{ref}"])
        return True, commit
    except Exception as exc:  # noqa: BLE001 - state push is best effort
        return False, str(exc)


def fetch_checkpoint(repo: Path, ref: str, destination: Path, remote: str = "origin") -> Checkpoint | None:
    def run(args: list[str]) -> str:
        proc = subprocess.run(args, cwd=str(repo), capture_output=True, text=True, timeout=120,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"{args} failed")
        return proc.stdout

    try:
        run(["git", "fetch", remote, ref])
        content = run(["git", "cat-file", "-p", "FETCH_HEAD:checkpoint.json"])
    except Exception:  # noqa: BLE001 - nothing to resume
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")
    data = json.loads(content)
    known = set(Checkpoint.__dataclass_fields__)
    return Checkpoint(**{key: value for key, value in data.items() if key in known})
