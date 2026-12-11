"""Verification: deterministic checks plus two independent judgements.

Three workers reporting success proves nothing. Verification starts from the
integrated commit: the same SHA is tested and reviewed, and approval is bound to
that SHA. Change the code and the approval is void.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ROLES
from .contract import Contract
from .providers import extract_json_object


@dataclass
class CheckResult:
    command: str
    exit_code: int
    output: str = ""

    @property
    def passed(self) -> bool:
        return self.exit_code == 0

    def to_dict(self) -> dict[str, Any]:
        return {"command": self.command, "exit_code": self.exit_code, "output": self.output[-4000:]}


@dataclass
class Verdict:
    verdict: str = "CHANGES_REQUESTED"
    summary: str = ""
    reviewed_sha: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.verdict.upper() == "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "reviewed_sha": self.reviewed_sha,
            "findings": self.findings,
        }


def run_checks(repo: Path, commands: list[str], timeout_s: int = 600) -> list[CheckResult]:
    env = {**os.environ, "CI": "1"}
    results: list[CheckResult] = []
    for command in commands:
        if not command.strip():
            continue
        try:
            proc = subprocess.run(
                command, shell=True, cwd=str(repo), capture_output=True, text=True,
                timeout=timeout_s, env=env,
            )
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            results.append(CheckResult(command, proc.returncode, output))
        except subprocess.TimeoutExpired:
            results.append(CheckResult(command, 124, f"timed out after {timeout_s}s"))
    return results


def all_passed(results: list[CheckResult]) -> bool:
    return bool(results) and all(result.passed for result in results)


def render_checks(results: list[CheckResult]) -> str:
    lines = []
    for result in results:
        state = "PASS" if result.passed else f"FAIL (exit {result.exit_code})"
        first = next((line for line in result.output.splitlines() if line.strip()), "")
        lines.append(f"- `{result.command}` → {state}" + (f" — `{first[:160]}`" if first else ""))
    return "\n".join(lines) or "- (no checks configured)"


def parse_verdict(payload: dict[str, Any] | None, text: str = "") -> Verdict:
    data = payload or extract_json_object(text) or {}
    verdict = str(data.get("verdict") or data.get("decision") or "").upper().replace(" ", "_")
    if verdict not in ("PASS", "CHANGES_REQUESTED"):
        # tolerate "approve", "LGTM", "changes requested" and friends
        raw = str(
            data.get("verdict") or data.get("decision") or data.get("summary") or text
        ).lower()
        if any(word in raw for word in ("pass", "approve", "l gt m", "lgtm", "accept")):
            verdict = "PASS"
        elif any(word in raw for word in ("change", "reject", "fail", "request")):
            verdict = "CHANGES_REQUESTED"
        else:
            verdict = "CHANGES_REQUESTED"
    findings = data.get("findings") or []
    if not isinstance(findings, list):
        findings = []
    return Verdict(
        verdict="PASS" if verdict == "PASS" else "CHANGES_REQUESTED",
        summary=str(data.get("summary") or text[:1500]),
        reviewed_sha=str(data.get("reviewed_sha") or ""),
        findings=[f for f in findings if isinstance(f, dict)],
    )


def route_findings(verdict: Verdict, contract: Contract) -> dict[str, list[dict[str, Any]]]:
    """Assign each defect to the role that owns the file it touches."""
    by_role: dict[str, list[dict[str, Any]]] = {}
    for finding in verdict.findings:
        owner = str(finding.get("owner") or "").strip()
        if owner not in ROLES:
            owner = contract.owner_of(str(finding.get("file", ""))) or ""
        if not owner:
            owner = "backend-engineer"
        by_role.setdefault(owner, []).append(finding)
    if not by_role and verdict.verdict != "PASS":
        by_role["backend-engineer"] = [{"file": "(unstated)", "problem": verdict.summary,
                                        "required_fix": verdict.summary}]
    return by_role


def false_confidence_warnings(checks: list[CheckResult], verdict: Verdict, changed: list[str]) -> list[str]:
    """Remind the human what green checks still do not prove."""
    notes = []
    if any(path.startswith(("tests/", "test_")) or "/test" in path for path in changed) and not checks:
        notes.append("tests changed but no checks were configured")
    if verdict.passed and not checks:
        notes.append("review passed without any executed checks")
    if verdict.reviewed_sha and verdict.reviewed_sha[:7] not in ("", "unknown"):
        notes.append(f"review recorded SHA {verdict.reviewed_sha[:7]}")
    return notes


def load_verdict_file(path: Path) -> Verdict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_verdict(data, "")
