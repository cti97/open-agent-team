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
    holdouts: list[dict[str, Any]] = field(default_factory=list)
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


def _git(repo: Path, args: list[str], stdin: str | None = None) -> str:
    proc = subprocess.run(
        args, cwd=str(repo), capture_output=True, text=True, input=stdin, timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"{args} failed")
    return proc.stdout.strip()


def push_file_ref(repo: Path, ref: str, file_name: str, content: bytes,
                  message: str, remote: str = "origin", force: bool = True) -> tuple[bool, str]:
    """Write one file as a one-file commit and push it to its own ref.

    Metadata lives on a ref of its own: it never mixes into the verified branch,
    and a fresh clone can recover it without a runner's disk.

    `force=False` makes the push a *create*, which git performs atomically: if the
    ref already exists the server rejects it. That is how a claim on an issue is
    made unique across a fleet without a lock service.
    """
    try:
        scratch = Path(repo) / ".agent" / "refs"
        scratch.mkdir(parents=True, exist_ok=True)
        file_path = scratch / file_name
        file_path.write_bytes(content)
        blob = _git(repo, ["git", "hash-object", "-w", str(file_path)])
        tree = _git(repo, ["git", "mktree"], stdin=f"100644 blob {blob}\t{file_name}\n")
        commit = _git(repo, ["git", "commit-tree", tree, "-m", message])
        _git(repo, ["git", "push", remote, f"{'+' if force else ''}{commit}:{ref}"])
        return True, commit
    except Exception as exc:  # noqa: BLE001 - state push is best effort
        return False, str(exc)


def delete_ref(repo: Path, ref: str, remote: str = "origin") -> tuple[bool, str]:
    try:
        _git(repo, ["git", "push", remote, f":{ref}"])
        return True, "deleted"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def fetch_file_ref(repo: Path, ref: str, file_name: str, remote: str = "origin") -> str | None:
    try:
        _git(repo, ["git", "fetch", remote, ref])
        return _git(repo, ["git", "cat-file", "-p", f"FETCH_HEAD:{file_name}"])
    except Exception:  # noqa: BLE001 - nothing to recover
        return None


def push_checkpoint(repo: Path, checkpoint: Checkpoint, ref: str, remote: str = "origin") -> tuple[bool, str]:
    """Push the checkpoint as a one-file commit on its own ref."""
    payload = json.dumps(checkpoint.to_dict(), indent=2).encode("utf-8")
    return push_file_ref(
        repo, ref, "checkpoint.json", payload, f"state: issue {checkpoint.issue} at {checkpoint.phase}", remote
    )


def fetch_checkpoint(repo: Path, ref: str, destination: Path, remote: str = "origin") -> Checkpoint | None:
    content = fetch_file_ref(repo, ref, "checkpoint.json", remote)
    if content is None:
        return None
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")
    data = json.loads(content)
    known = set(Checkpoint.__dataclass_fields__)
    return Checkpoint(**{key: value for key, value in data.items() if key in known})
