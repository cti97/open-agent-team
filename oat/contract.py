"""The work contract: one issue, decomposed into owned tasks, approved by a human.

The Architect proposes it; a person approves it; every worker reads it. Nothing
else in the pipeline is allowed to invent requirements.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import ROLES
from .roles import IMPLEMENTATION_ROLES

CONTRACT_DIR = "docs/work-items"
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.S)
JSON_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


class ContractError(ValueError):
    pass


@dataclass
class Task:
    id: str
    role: str
    title: str
    brief: str
    files: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)


@dataclass
class Contract:
    issue: int
    title: str
    summary: str = ""
    acceptance_criteria: list[str] = field(default_factory=list)
    shared_contracts: list[str] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    approved: bool = False
    path: Path | None = None

    # -- lookups ---------------------------------------------------------- #
    def task(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(task_id)

    def ownership(self) -> dict[str, list[str]]:
        mapping: dict[str, list[str]] = {}
        for task in self.tasks:
            mapping.setdefault(task.role, []).extend(task.files)
        return mapping

    def owner_of(self, path: str) -> str | None:
        best: tuple[int, str] | None = None
        for task in self.tasks:
            for pattern in task.files:
                if _matches(path, pattern):
                    score = len(pattern.replace("*", ""))
                    if best is None or score > best[0]:
                        best = (score, task.role)
        return best[1] if best else None

    def ordered_tasks(self) -> list[Task]:
        """Topological order (dependencies first), stable within a level."""
        remaining = {task.id: task for task in self.tasks}
        done: list[Task] = []
        seen: set[str] = set()
        while remaining:
            ready = [
                task for task in remaining.values()
                if all(dep in seen or dep not in remaining for dep in task.depends_on)
            ]
            if not ready:  # cycle — validation should have caught it
                ready = list(remaining.values())[:1]
            for task in sorted(ready, key=lambda t: t.id):
                done.append(task)
                seen.add(task.id)
                remaining.pop(task.id, None)
        return done

    def to_plan(self) -> dict[str, Any]:
        return {
            "issue": self.issue,
            "title": self.title,
            "summary": self.summary,
            "acceptance_criteria": self.acceptance_criteria,
            "shared_contracts": self.shared_contracts,
            "open_questions": self.open_questions,
            "tasks": [
                {
                    "id": t.id,
                    "role": t.role,
                    "title": t.title,
                    "brief": t.brief,
                    "files": t.files,
                    "depends_on": t.depends_on,
                    "checks": t.checks,
                }
                for t in self.tasks
            ],
        }


def _matches(path: str, pattern: str) -> bool:
    path = path.lstrip("./")
    pattern = pattern.lstrip("./")
    if fnmatch.fnmatch(path, pattern):
        return True
    if pattern.endswith("/") and path.startswith(pattern):
        return True
    # `src/api` owns everything below it
    if not any(ch in pattern for ch in "*?[") and (path == pattern or path.startswith(pattern.rstrip("/") + "/")):
        return True
    return False


# --------------------------------------------------------------------------- #
# Build / render / parse
# --------------------------------------------------------------------------- #


def contract_path(root: Path, issue: int) -> Path:
    return root / CONTRACT_DIR / f"issue-{issue}.md"


ROLE_ALIASES = {
    "architect": "architect",
    "backend": "backend-engineer",
    "backend engineer": "backend-engineer",
    "backend-engineer": "backend-engineer",
    "backend developer": "backend-engineer",
    "server": "backend-engineer",
    "developer": "backend-engineer",
    "engineer": "backend-engineer",
    "frontend": "frontend-engineer",
    "frontend engineer": "frontend-engineer",
    "frontend-engineer": "frontend-engineer",
    "frontend developer": "frontend-engineer",
    "ui": "frontend-engineer",
    "client": "frontend-engineer",
    "test": "test-engineer",
    "tests": "test-engineer",
    "tester": "test-engineer",
    "qa": "test-engineer",
    "test engineer": "test-engineer",
    "test-engineer": "test-engineer",
    "reviewer": "code-reviewer",
    "code reviewer": "code-reviewer",
    "code-reviewer": "code-reviewer",
    "release": "release-engineer",
    "release engineer": "release-engineer",
    "release-engineer": "release-engineer",
}

_TASK_FIELDS = {
    "files": ("files", "owned_files", "ownedFiles", "paths", "file", "ownership", "scope"),
    "brief": ("brief", "description", "details", "instructions", "task", "work"),
    "depends_on": ("depends_on", "dependencies", "dependsOn", "after", "blocked_by"),
    "checks": ("checks", "check", "verification", "commands"),
}


def _first(raw: dict[str, Any], field: str) -> Any:
    for key in _TASK_FIELDS[field]:
        if key in raw and raw[key] not in (None, "", []):
            return raw[key]
    return None


def _as_list(value: Any) -> list[Any]:
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _text(value: Any) -> str:
    """Accept 'a string' or {'description': 'a string'} (models produce both)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("description", "text", "criterion", "criteria", "name", "title", "statement"):
            if isinstance(value.get(key), str):
                return value[key]
    return str(value)


def normalize_role(value: Any) -> str:
    role = str(value or "").strip().lower().replace("_", "-")
    return ROLE_ALIASES.get(role, ROLE_ALIASES.get(role.replace("-", " "), role))


def from_plan(plan: dict[str, Any], issue: int) -> Contract:
    """Build a Contract from whatever shape the model actually returned.

    Open-weight models are less reliable about schema than frontier ones, so the
    field names they invent (`owned_files` for `files`, `dependencies` for
    `depends_on`, objects instead of strings for criteria) are normalised here.
    Missing ownership is *not* invented: that task fails validation.
    """
    if not isinstance(plan, dict):
        raise ContractError("architect plan must be a JSON object")

    raw_tasks = plan.get("tasks") or plan.get("work_items") or plan.get("assignments") or []
    if isinstance(raw_tasks, dict):
        raw_tasks = [dict(value, id=key) if isinstance(value, dict) else {"id": key, "title": str(value)}
                     for key, value in raw_tasks.items()]

    tasks = []
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            continue
        files = _as_list(_first(raw, "files"))
        tasks.append(
            Task(
                id=str(raw.get("id") or raw.get("task_id") or f"T{len(tasks) + 1}"),
                role=normalize_role(raw.get("role") or raw.get("owner") or raw.get("agent")),
                title=str(raw.get("title") or raw.get("name") or "untitled task"),
                brief=_text(_first(raw, "brief") or ""),
                files=[str(f if not isinstance(f, dict) else f.get("path", "")) for f in files if f],
                depends_on=[str(d) for d in _as_list(_first(raw, "depends_on"))],
                checks=[_text(c) for c in _as_list(_first(raw, "checks"))],
            )
        )

    return Contract(
        issue=int(plan.get("issue") or issue),
        title=str(plan.get("title") or f"Issue #{issue}"),
        summary=str(plan.get("summary") or ""),
        acceptance_criteria=[_text(c) for c in _as_list(plan.get("acceptance_criteria"))],
        shared_contracts=[_text(c) for c in _as_list(plan.get("shared_contracts"))],
        tasks=tasks,
        open_questions=[_text(q) for q in _as_list(plan.get("open_questions"))],
    )


def validate(contract: Contract) -> list[str]:
    problems: list[str] = []
    if not contract.acceptance_criteria:
        problems.append("no acceptance criteria; the issue cannot be verified")
    if not contract.tasks:
        problems.append("no tasks assigned")
    ids = [t.id for t in contract.tasks]
    if len(ids) != len(set(ids)):
        problems.append("duplicate task ids")

    owners: dict[str, str] = {}
    for task in contract.tasks:
        if task.role not in ROLES:
            problems.append(f"{task.id}: unknown role '{task.role}'")
        elif task.role not in IMPLEMENTATION_ROLES:
            problems.append(
                f"{task.id}: role '{task.role}' cannot take an implementation assignment "
                f"(use one of {', '.join(IMPLEMENTATION_ROLES)})"
            )
        if not task.files:
            problems.append(f"{task.id}: no owned files — ownership must be explicit")
        for path in task.files:
            for existing, other in owners.items():
                if existing == path and other != task.id:
                    problems.append(f"file '{path}' is claimed by both {other} and {task.id}")
            owners[path] = task.id
        for dep in task.depends_on:
            if dep not in ids:
                problems.append(f"{task.id}: depends on unknown task '{dep}'")
    if _has_cycle(contract.tasks):
        problems.append("dependency cycle between tasks")
    return problems


def _has_cycle(tasks: list[Task]) -> bool:
    graph = {t.id: [d for d in t.depends_on if any(o.id == d for o in tasks)] for t in tasks}
    state: dict[str, int] = {}

    def visit(node: str) -> bool:
        if state.get(node) == 1:
            return True
        if state.get(node) == 2:
            return False
        state[node] = 1
        if any(visit(dep) for dep in graph.get(node, [])):
            return True
        state[node] = 2
        return False

    return any(visit(node) for node in list(graph))


def render(contract: Contract) -> str:
    front = (
        "---\n"
        "oat_contract: 1\n"
        f"issue: {contract.issue}\n"
        f"approved: {'true' if contract.approved else 'false'}\n"
        "---\n"
    )
    body = [f"# Issue #{contract.issue} — {contract.title}\n"]
    if contract.summary:
        body.append(contract.summary + "\n")
    body.append("## Acceptance criteria\n")
    if contract.acceptance_criteria:
        body.extend(f"- {item}" for item in contract.acceptance_criteria)
    else:
        body.append("- (none recorded — do not start work)")
    if contract.shared_contracts:
        body.append("\n## Shared contracts\n")
        body.extend(f"- {item}" for item in contract.shared_contracts)
    body.append("\n## Tasks\n")
    for task in contract.tasks:
        body.append(f"### {task.id} · {task.role} · {task.title}\n")
        body.append(f"- **Files:** {', '.join(task.files) or '(none)'}")
        body.append(f"- **Depends on:** {', '.join(task.depends_on) or 'none'}")
        if task.checks:
            body.append(f"- **Checks:** {'; '.join(task.checks)}")
        body.append("")
        body.append(task.brief.strip() or "(no brief)")
        body.append("")
    if contract.open_questions:
        body.append("## Open questions\n")
        body.extend(f"- {item}" for item in contract.open_questions)
    machine = json.dumps(contract.to_plan(), indent=2, ensure_ascii=False)
    return front + "\n" + "\n".join(body) + "\n## Machine-readable contract\n\n```json\n" + machine + "\n```\n"


def parse(path: Path) -> Contract:
    text = Path(path).read_text(encoding="utf-8")
    match = FRONTMATTER_RE.match(text)
    if not match:
        raise ContractError(f"{path} has no oat frontmatter")
    approved = re.search(r"^approved:\s*true\s*$", match.group(1), re.M) is not None
    blocks = JSON_BLOCK_RE.findall(match.group(2))
    if not blocks:
        raise ContractError(f"{path} has no machine-readable JSON block")
    try:
        plan = json.loads(blocks[-1])
    except json.JSONDecodeError as exc:
        raise ContractError(f"{path}: invalid contract JSON: {exc}") from exc
    contract = from_plan(plan, int(plan.get("issue") or 0))
    contract.approved = approved
    contract.path = Path(path)
    return contract


def write(contract: Contract, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(contract), encoding="utf-8")
    contract.path = path
    return path


def set_approved(path: Path, approved: bool = True) -> Contract:
    text = Path(path).read_text(encoding="utf-8")
    match = FRONTMATTER_RE.match(text)
    if not match:
        raise ContractError(f"{path} has no oat frontmatter")
    front = match.group(1)
    front = re.sub(r"^approved:.*$", f"approved: {'true' if approved else 'false'}", front, flags=re.M)
    Path(path).write_text(f"---\n{front}\n---\n{match.group(2)}", encoding="utf-8")
    return parse(path)


def render_task_prompt(contract: Contract, task: Task, contract_rel: str, start_sha: str) -> str:
    deps = [contract.task(dep) for dep in task.depends_on]
    lines = [
        f"Assignment {task.id}: {task.title}",
        f"Contract: {contract_rel} (read it first with read_file)",
        f"Starting commit for this batch: {start_sha}",
        "",
        "Your brief:",
        task.brief.strip() or "(see the contract)",
        "",
        "Files you own (do not edit anything else):",
        *[f"  - {path}" for path in task.files],
        "",
    ]
    if task.checks:
        lines += ["Checks to run before you finish:", *[f"  - {check}" for check in task.checks], ""]
    if contract.shared_contracts:
        lines += ["Shared contracts you must honor:", *[f"  - {item}" for item in contract.shared_contracts], ""]
    if deps:
        lines += [
            "This work depends on completed tasks; their commits are already in your starting commit:",
            *[f"  - {dep.id}: {dep.title} ({dep.role})" for dep in deps],
            "",
        ]
    lines += [
        "Acceptance criteria for the issue (your part must serve these):",
        *[f"  - {item}" for item in contract.acceptance_criteria],
        "",
        "Finish by calling the finishing tool with a summary, the checks you ran and any blockers.",
    ]
    return "\n".join(lines)
