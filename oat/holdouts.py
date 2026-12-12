"""Hidden acceptance checks: authored with the contract, never shown to builders.

The gap this closes is *evaluation independence*. A test engineer and a reviewer
are separate roles, but both judge against the same contract the builder read —
so a builder that misunderstands a criterion is graded on its own misreading.

Holdouts are authored by the Architect before any code exists, stored outside the
integration branch (a gitignored directory locally, their own ref remotely), and
executed only during verification. Workers never see the command, the assertion,
its output, or the failure text fed back to a repair agent.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state import fetch_file_ref, push_file_ref

HOLDOUT_DIR = ".agent/holdouts"
STATE_FILE = "holdouts.json"

#: Extra refusals on top of the worker bash denylist: reading the holdout ref is
#: the one command that would turn a hidden check back into a visible one.
HOLDOUT_FORBIDDEN: list[tuple[str, str]] = [
    (r"\bgit\s+fetch\b", "git fetch"),
    (r"\bgit\s+ls-remote\b", "git ls-remote"),
    (r"\bgit\s+archive\b", "git archive"),
    (r"/holdouts/", "the holdouts ref"),
    (r"rm\s+-rf\s+/(\s|$)", "recursive delete of root"),
    (r"\bcurl\b[^|]*\|\s*(ba)?sh\b", "pipe a download into a shell"),
]


class HoldoutError(ValueError):
    pass


@dataclass
class Holdout:
    id: str
    name: str
    command: str
    expect_exit: int = 0
    expect_stdout: str = ""
    timeout_s: int = 300

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "command": self.command,
            "expect_exit": self.expect_exit,
            "expect_stdout": self.expect_stdout,
            "timeout_s": self.timeout_s,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Holdout":
        return cls(
            id=str(data.get("id") or ""),
            name=str(data.get("name") or data.get("id") or "holdout"),
            command=str(data.get("command") or ""),
            expect_exit=int(data.get("expect_exit") or 0),
            expect_stdout=str(data.get("expect_stdout") or ""),
            timeout_s=int(data.get("timeout_s") or 300),
        )


@dataclass
class HoldoutResult:
    holdout_id: str
    name: str
    exit_code: int
    passed: bool
    output: str = ""
    #: set when the failure is the *check's* fault (it does not parse, its binary is
    #: missing). Such a check cannot grade anything, so it must not blame the build.
    invalid: str = ""

    def to_dict(self) -> dict[str, Any]:
        # No command and no assertion text: this lands in the checkpoint, which is
        # pushed to origin. Detail stays in the local evidence file.
        payload = {
            "id": self.holdout_id,
            "name": self.name,
            "exit_code": self.exit_code,
            "passed": self.passed,
        }
        if self.invalid:
            payload["invalid"] = self.invalid
        return payload


def malformed_reason(exit_code: int, output: str) -> str:
    """Is this failure the check's fault rather than the build's?

    Two unambiguous cases: a missing executable, and an inline `python -c` payload
    that does not parse. Python's traceback for an import of broken *project* code
    also mentions `<string>` (the import line), so only the **last** frame counts:
    it names the file the error actually lives in.
    """
    if exit_code == 127:
        return "the command or executable does not exist"
    if "SyntaxError" in output or "IndentationError" in output:
        frames = re.findall(r'File "([^"]+)", line \d+', output)
        if frames and frames[-1] == "<string>":
            return "the inline command is not valid Python"
    return ""


# --------------------------------------------------------------------------- #
# Authoring
# --------------------------------------------------------------------------- #


def parse(plan: dict[str, Any] | None) -> list[Holdout]:
    """Read holdouts out of whatever the Architect returned.

    Accepted shapes: `holdouts` / `holdout_checks` / `hidden_checks` as a list of
    objects, a list of command strings, or a mapping id -> object.
    """
    if not isinstance(plan, dict):
        return []
    raw = (
        plan.get("holdouts")
        or plan.get("holdout_checks")
        or plan.get("hidden_checks")
        or plan.get("hidden_acceptance_checks")
        or plan.get("holdout")
        or []
    )
    if isinstance(raw, dict):
        raw = [dict(value, id=key) if isinstance(value, dict) else {"id": key, "command": value}
               for key, value in raw.items()]
    if isinstance(raw, str):
        raw = [raw]

    holdouts: list[Holdout] = []
    for index, item in enumerate(raw, start=1):
        if isinstance(item, str):
            item = {"command": item}
        if not isinstance(item, dict):
            continue
        command = str(item.get("command") or item.get("run") or item.get("cmd") or "").strip()
        name = str(item.get("name") or item.get("title") or item.get("id") or f"holdout {index}")
        holdouts.append(
            Holdout(
                id=str(item.get("id") or f"H{index}"),
                name=name,
                command=command,
                expect_exit=int(item.get("expect_exit") or item.get("exit_code") or 0),
                expect_stdout=str(
                    item.get("expect_stdout") or item.get("stdout_contains") or item.get("expect") or ""
                ),
                timeout_s=int(item.get("timeout_s") or 300),
            )
        )
    return _dedupe(holdouts)


def _dedupe(holdouts: list[Holdout]) -> list[Holdout]:
    seen: dict[str, int] = {}
    out: list[Holdout] = []
    for holdout in holdouts:
        if holdout.id in seen:
            seen[holdout.id] += 1
            holdout.id = f"{holdout.id}-{seen[holdout.id]}"
        else:
            seen[holdout.id] = 1
        out.append(holdout)
    return out


def problems(holdouts: list[Holdout]) -> list[str]:
    found: list[str] = []
    if not holdouts:
        return found
    for holdout in holdouts:
        if not holdout.command:
            found.append(f"{holdout.id}: no command, so the check cannot run")
            continue
        for pattern, label in HOLDOUT_FORBIDDEN:
            if re.search(pattern, holdout.command, re.I):
                found.append(f"{holdout.id}: refused `{label}` — a holdout must only observe the build")
                break
    if len({h.id for h in holdouts}) != len(holdouts):
        found.append("duplicate holdout ids")
    return found


def acceptable(holdouts: list[Holdout]) -> list[Holdout]:
    """Drop the entries the validator rejected; keep the rest."""
    kept = []
    for holdout in holdouts:
        if not holdout.command:
            continue
        if any(re.search(pattern, holdout.command, re.I) for pattern, _ in HOLDOUT_FORBIDDEN):
            continue
        kept.append(holdout)
    return kept


# --------------------------------------------------------------------------- #
# Storage: local gitignored file + its own ref
# --------------------------------------------------------------------------- #


def path(repo: Path, issue: int) -> Path:
    return Path(repo) / HOLDOUT_DIR / f"issue-{issue}.json"


def ref(prefix: str, issue: int) -> str:
    return f"refs/heads/{prefix}/holdouts/issue-{issue}"


def store(repo: Path, issue: int, holdouts: list[Holdout]) -> Path:
    target = path(repo, issue)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"issue": issue, "holdouts": [h.to_dict() for h in holdouts]}, indent=2),
        encoding="utf-8",
    )
    return target


def load(repo: Path, issue: int) -> list[Holdout]:
    target = path(repo, issue)
    if not target.exists():
        return []
    data = json.loads(target.read_text(encoding="utf-8"))
    return [Holdout.from_dict(item) for item in data.get("holdouts", [])]


def push(repo: Path, issue: int, prefix: str) -> tuple[bool, str]:
    payload = json.dumps(
        {"issue": issue, "holdouts": [h.to_dict() for h in load(repo, issue)]}, indent=2
    ).encode("utf-8")
    return push_file_ref(repo, ref(prefix, issue), STATE_FILE, payload, f"holdouts: issue {issue}")


def fetch(repo: Path, issue: int, prefix: str) -> list[Holdout]:
    """Recover holdouts on a runner that has never seen this issue."""
    content = fetch_file_ref(repo, ref(prefix, issue), STATE_FILE)
    if content is None:
        return []
    data = json.loads(content)
    holdouts = [Holdout.from_dict(item) for item in data.get("holdouts", [])]
    if holdouts:
        store(repo, issue, holdouts)
    return holdouts


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #


def run(workdir: Path, holdouts: list[Holdout], default_timeout_s: int = 300) -> list[HoldoutResult]:
    if not holdouts:
        return []
    env = {**os.environ, "CI": "1"}
    results: list[HoldoutResult] = []
    for holdout in holdouts:
        timeout = holdout.timeout_s or default_timeout_s
        try:
            proc = subprocess.run(
                holdout.command, shell=True, cwd=str(workdir), capture_output=True,
                text=True, timeout=timeout, env=env,
            )
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            passed = proc.returncode == holdout.expect_exit
            if passed and holdout.expect_stdout and holdout.expect_stdout not in output:
                passed = False
            invalid = "" if passed else malformed_reason(proc.returncode, output)
            results.append(
                HoldoutResult(holdout.id, holdout.name, proc.returncode, passed, output[-4000:], invalid)
            )
        except subprocess.TimeoutExpired:
            results.append(
                HoldoutResult(holdout.id, holdout.name, 124, False, f"timed out after {timeout}s")
            )
        except OSError as exc:  # pragma: no cover - shell missing
            results.append(
                HoldoutResult(holdout.id, holdout.name, 127, False, str(exc), "the shell is unusable")
            )
    return results


def all_passed(results: list[HoldoutResult]) -> bool:
    return bool(results) and all(result.passed and not result.invalid for result in results)


def malformed(results: list[HoldoutResult]) -> list[str]:
    """Checks that could not grade anything — a contract defect, not a code defect."""
    return [f"{result.holdout_id} ({result.name}): {result.invalid}" for result in results if result.invalid]


def summary(results: list[HoldoutResult]) -> str:
    if not results:
        return "no hidden holdout checks were authored"
    broken = [result for result in results if result.invalid]
    if broken:
        return "hidden holdout checks are malformed: " + ", ".join(
            f"{result.name} ({result.invalid})" for result in broken
        )
    failed = [result for result in results if not result.passed]
    if not failed:
        return f"hidden holdout checks: {len(results)}/{len(results)} passed"
    return "hidden holdout checks failed: " + ", ".join(
        f"{result.name} (exit {result.exit_code})" for result in failed
    )


def findings(results: list[HoldoutResult]) -> list[dict[str, Any]]:
    """Findings safe to hand a repair agent: a name and an exit code, nothing else.

    The command, the assertion and the captured output stay in the local evidence
    file. A builder that could read them would be graded on a test it can see.
    """
    return [
        {
            "file": "(hidden acceptance check)",
            "problem": f"a held-out check named '{result.name}' failed (exit {result.exit_code})",
            "required_fix": (
                "The check is deliberately withheld. Re-read the acceptance criteria and the "
                "contract, find the behaviour that does not hold, and fix the implementation."
            ),
        }
        for result in results
        if not result.passed
    ]


def render_human(holdouts: list[Holdout]) -> str:
    if not holdouts:
        return "No holdout checks recorded for this issue."
    lines = [
        f"{len(holdouts)} hidden acceptance check(s). Workers never see these.\n",
    ]
    for holdout in holdouts:
        lines.append(f"- {holdout.id} · {holdout.name}")
        lines.append(f"    command:      {holdout.command}")
        lines.append(f"    expect exit:  {holdout.expect_exit}")
        if holdout.expect_stdout:
            lines.append(f"    expect text:  {holdout.expect_stdout}")
    return "\n".join(lines)


def render_evidence(results: list[HoldoutResult], holdouts_by_id: dict[str, Holdout]) -> str:
    """Local-only detail: what ran, what it printed."""
    if not results:
        return "## Hidden holdouts\n(none authored)\n"
    lines = ["## Hidden holdouts", "", "| id | name | exit | verdict |", "|---|---|---|---|"]
    for result in results:
        lines.append(
            f"| {result.holdout_id} | {result.name} | {result.exit_code} | "
            f"{'MALFORMED' if result.invalid else ('PASS' if result.passed else 'FAIL')} |"
        )
    lines.append("")
    for result in results:
        holdout = holdouts_by_id.get(result.holdout_id)
        lines.append(f"### {result.holdout_id} · {result.name}")
        if holdout:
            lines.append(f"```\n$ {holdout.command}\n```")
        lines.append(f"exit {result.exit_code}")
        if result.output:
            lines.append(f"```\n{result.output[:2000]}\n```")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Checkpoint-facing helpers
# --------------------------------------------------------------------------- #


def to_checkpoint(results: list[HoldoutResult]) -> list[dict[str, Any]]:
    return [result.to_dict() for result in results]


def names(holdouts: list[Holdout]) -> list[str]:
    return [f"{holdout.id}: {holdout.name}" for holdout in holdouts]


def merge_findings(verdict_findings: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = list(verdict_findings)
    merged.extend(extra)
    return merged
