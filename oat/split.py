"""Split one release intent into linked, dependency-ordered issues.

The planning decision is the model's; everything that makes the result safe is
code. A plan is accepted only when it has 2..8 parts, every part has a title and
a body, every dependency names another part, and the graph is acyclic. Issues
are then filed in dependency order, so each part can carry the real issue
numbers it waits for instead of a promise in prose.

The queue is the other half: `capability:<name>` labels filter which worker may
take a part, and `depends-on:<n>` labels keep a dependent out of the ready set
until its dependency closes. `oat split` marks the umbrella with
`queue.split_label`, so the parent is never handed out as work.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .feedback import next_issue_number
from .providers import extract_json_object

MAX_PARTS = 8
PART_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
CAPABILITY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
ISSUE_URL_RE = re.compile(r"/issues/(\d+)\s*$")


class SplitError(ValueError):
    pass


@dataclass
class Part:
    key: str
    title: str
    body: str
    depends_on: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    priority: int | None = None
    issue: int = 0


@dataclass
class SplitPlan:
    parent: int
    title: str
    parts: list[Part]
    open_questions: list[str] = field(default_factory=list)

    def ordered(self) -> list[Part]:
        """Dependencies first; stable by key inside one level."""
        remaining = {part.key: part for part in self.parts}
        done: list[Part] = []
        seen: set[str] = set()
        while remaining:
            ready = [
                part for part in remaining.values()
                if all(dependency in seen for dependency in part.depends_on)
            ]
            if not ready:
                cycle = ", ".join(sorted(remaining))
                raise SplitError(f"the split has a dependency cycle among: {cycle}")
            for part in sorted(ready, key=lambda item: item.key):
                done.append(part)
                seen.add(part.key)
                remaining.pop(part.key, None)
        return done


# --------------------------------------------------------------------------- #
# The model's plan, validated
# --------------------------------------------------------------------------- #


def _as_keys(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = list(value)
    if isinstance(value, str):
        value = [piece for piece in re.split(r"[,\s]+", value) if piece]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SplitError(f"{where} must be a list of part keys")
    keys: list[str] = []
    for item in value:
        key = item.strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def _as_capabilities(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [piece for piece in re.split(r"[,\s]+", value) if piece]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise SplitError(f"{where} must be a list of capability names")
    names: list[str] = []
    for item in value:
        name = item.strip().lower()
        if not name:
            continue
        if not CAPABILITY_RE.match(name):
            raise SplitError(f"{where} has {item!r}, which is not a label-safe capability")
        if name not in names:
            names.append(name)
    return names


def _as_priority(value: Any, where: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise SplitError(f"{where} priority must be an integer or pN")
    if isinstance(value, int):
        priority = value
    elif isinstance(value, str) and re.fullmatch(r"p?\d+", value.strip(), re.I):
        priority = int(value.strip().lstrip("pP"))
    else:
        raise SplitError(f"{where} priority must be an integer or pN")
    if priority < 0:
        raise SplitError(f"{where} priority must not be negative")
    return priority


def plan_from_text(text: str, *, parent: int) -> SplitPlan:
    """Validate the planner's JSON. Nothing is filed here."""
    data = extract_json_object(text)
    if not isinstance(data, dict):
        raise SplitError("the planner did not return a JSON object; ask for a plan with a `parts` list")
    raw_parts = data.get("parts")
    if not isinstance(raw_parts, list):
        raise SplitError("the planner's JSON has no `parts` list")
    if len(raw_parts) < 2:
        raise SplitError("a split needs at least 2 parts")
    if len(raw_parts) > MAX_PARTS:
        raise SplitError(f"a split may have at most {MAX_PARTS} parts")

    parts: list[Part] = []
    keys: set[str] = set()
    for index, raw in enumerate(raw_parts):
        where = f"part {index + 1}"
        if not isinstance(raw, dict):
            raise SplitError(f"{where} is not an object")
        key = str(raw.get("key") or raw.get("id") or f"part-{index + 1}").strip()
        if not PART_KEY_RE.match(key):
            raise SplitError(f"{where} key {key!r} is not a short identifier")
        if key in keys:
            raise SplitError(f"duplicate part key {key!r}")
        keys.add(key)
        where = f"part {key!r}"
        title = str(raw.get("title") or "").strip()
        if not title:
            raise SplitError(f"{where} has no title")
        body = str(raw.get("body") or raw.get("brief") or "").strip()
        if not body:
            raise SplitError(f"{where} has no body")
        parts.append(Part(
            key=key,
            title=title,
            body=body,
            depends_on=_as_keys(raw.get("depends_on") or raw.get("dependencies"), f"{where} depends_on"),
            capabilities=_as_capabilities(
                raw.get("capabilities") or raw.get("needs"), f"{where} capabilities"
            ),
            priority=_as_priority(raw.get("priority"), where),
        ))

    for part in parts:
        for dependency in part.depends_on:
            if dependency == part.key:
                raise SplitError(f"part {part.key!r} depends on itself")
            if dependency not in keys:
                raise SplitError(
                    f"part {part.key!r} depends on {dependency!r}, which is not in the plan"
                )

    questions = data.get("open_questions") or []
    if not isinstance(questions, list):
        questions = []
    plan = SplitPlan(
        parent=parent,
        title=str(data.get("title") or "").strip(),
        parts=parts,
        open_questions=[str(question).strip() for question in questions if str(question).strip()],
    )
    plan.ordered()  # raises on a cycle before anything is filed
    return plan


# --------------------------------------------------------------------------- #
# Asking the planner
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = """\
You are the architect for a small software team. Split one release intent into
independently runnable GitHub issues.

Return ONE JSON object, no prose outside it:

{"parts": [{"key": "short-id", "title": "...", "body": "...",
            "depends_on": ["other-key"], "capabilities": ["python"],
            "priority": 0}],
 "open_questions": ["..."]}

Rules:
- 2 to 8 parts. Each part is a self-contained issue a team can build and verify alone.
- Dependencies are part keys; they must exist and must not form a cycle. A part
  that another part builds on comes first.
- Every part needs a concrete body: context, scope, and acceptance criteria.
  Do not write a placeholder like "implement the API".
- Capabilities name what a worker needs (python, node, docker, gpu, frontend).
  Omit the field when any worker can do it.
- Priority is optional; 0 is most urgent. Use it only when the intent implies an order.
- Do not invent requirements. Put ambiguity in open_questions instead.
"""


def _planner_messages(cfg, parent: dict[str, Any]) -> list[dict[str, str]]:
    if cfg.queue.priority_labels:
        labels = ", ".join(
            f"{index}={label}" for index, label in enumerate(cfg.queue.priority_labels)
        )
        priority_rule = (
            f"Priority labels (index=label): {labels}. `priority` is an index into that list; "
            "omit it when the intent does not imply an order."
        )
    else:
        priority_rule = "No priority labels are configured; omit `priority` from every part."
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Release intent: #{parent['number']} {parent.get('title', '')}\n\n"
                f"{parent.get('body', '')}\n\n"
                f"{priority_rule}\n"
                "Return the JSON object now."
            ),
        },
    ]


def plan(cfg, provider, parent: dict[str, Any]) -> SplitPlan:
    """Ask the Architect, then validate its answer. No board or GitHub call."""
    role = cfg.role("architect")
    try:
        response = provider.chat(
            _planner_messages(cfg, parent),
            model=role.resolved_model(cfg.provider),
            temperature=role.temperature,
            role="architect",
        )
    except Exception as exc:  # ProviderError and transport failures alike
        raise SplitError(f"the planner failed: {exc}") from exc
    return plan_from_text(response.content, parent=int(parent["number"]))


# --------------------------------------------------------------------------- #
# Reading the intent
# --------------------------------------------------------------------------- #


def _parent_path(cfg, issue: int) -> Path:
    return cfg.root / "docs" / "work-items" / f"issue-{issue}.request.md"


def read_parent(cfg, issue: int, *, gh: str = "gh") -> dict[str, Any]:
    if cfg.project.issue_source == "file":
        path = _parent_path(cfg, issue)
        if not path.exists():
            raise SplitError(f"no request file for issue #{issue}: {path}")
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        title = lines[0].lstrip("# ").strip() if lines else f"issue {issue}"
        return {"number": issue, "title": title, "body": "\n".join(lines[1:]).strip(), "labels": []}

    try:
        proc = subprocess.run(
            [gh, "issue", "view", str(issue), "--json", "number,title,body,labels"],
            cwd=str(cfg.root), capture_output=True, text=True, timeout=60,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        raise SplitError(f"gh issue view is unusable: {exc}") from exc
    if proc.returncode != 0:
        raise SplitError(f"gh issue view #{issue} failed: {proc.stderr.strip()[:200]}")
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SplitError(f"gh returned something that is not JSON for #{issue}") from exc
    return {
        "number": int(data.get("number") or issue),
        "title": str(data.get("title") or ""),
        "body": str(data.get("body") or ""),
        "labels": [str(label.get("name")) for label in data.get("labels") or [] if isinstance(label, dict)],
    }


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #


def _run(cfg, gh: str, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [gh, *args], cwd=str(cfg.root), capture_output=True, text=True, timeout=120,
        )
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _issue_number(stdout: str) -> int | None:
    match = ISSUE_URL_RE.search(stdout.strip())
    if match:
        return int(match.group(1))
    match = re.search(r"#(\d+)\b", stdout)
    return int(match.group(1)) if match else None


def _issue_body(plan: SplitPlan, part: Part) -> str:
    dependencies = [item for item in plan.parts if item.key in part.depends_on]
    if dependencies:
        header = (
            f"Part of #{plan.parent}. Depends on "
            + ", ".join(f"#{item.issue}" for item in dependencies) + "."
        )
    else:
        header = f"Part of #{plan.parent}. This part has no dependencies."
    lines = [header, "", part.body.strip()]
    if part.capabilities:
        lines += ["", f"Worker capabilities: {', '.join(part.capabilities)}"]
    if dependencies:
        lines += ["", "<!-- oat:depends-on " + ", ".join(str(item.issue) for item in dependencies) + " -->"]
    lines += ["", "---", f"Split from #{plan.parent} by `oat split`."]
    return "\n".join(lines) + "\n"


def _gh_labels(cfg, plan: SplitPlan, part: Part, dependencies: list[Part]) -> list[str]:
    labels = [cfg.queue.label]
    labels += [f"{cfg.queue.capability_prefix}{name}" for name in part.capabilities]
    if part.priority is not None:
        labels.append(cfg.queue.priority_labels[part.priority])
    labels += [f"{cfg.queue.depends_on_prefix}{item.issue}" for item in dependencies]
    return labels


def _mark_parent(cfg, plan: SplitPlan, problems: list[str]) -> None:
    path = _parent_path(cfg, plan.parent)
    if not path.exists():
        problems.append(
            f"the parent request file {path.name} does not exist; it was not marked as split"
        )
        return
    text = path.read_text(encoding="utf-8")
    if "<!-- oat:split-parent -->" not in text:
        path.write_text(text.rstrip() + "\n\n<!-- oat:split-parent -->\n", encoding="utf-8")


def create(cfg, plan: SplitPlan, *, gh: str = "gh") -> tuple[list[Part], list[str]]:
    """File the plan. Returns the parts that exist and any non-fatal problems.

    The priority labels are checked before the first issue is created, so a bad
    plan cannot leave a half-labelled split behind.
    """
    for part in plan.parts:
        if part.priority is not None and part.priority >= len(cfg.queue.priority_labels):
            raise SplitError(
                f"part {part.key!r} asks for priority {part.priority}, but only "
                f"{len(cfg.queue.priority_labels)} priority label(s) are configured"
            )

    order = plan.ordered()
    problems: list[str] = []
    created: list[Part] = []

    if cfg.project.issue_source == "file":
        number = next_issue_number(cfg)
        work = cfg.root / "docs" / "work-items"
        work.mkdir(parents=True, exist_ok=True)
        for part in order:
            path = work / f"issue-{number}.request.md"
            part.issue = number
            markers = [
                f"<!-- oat:capability {name} -->" for name in part.capabilities
            ]
            if part.priority is not None:
                markers.append(f"<!-- oat:priority {part.priority} -->")
            body = _issue_body(plan, part)
            if markers:
                body += "\n" + "\n".join(markers) + "\n"
            path.write_text(f"# {part.title}\n\n{body}", encoding="utf-8")
            created.append(part)
            number += 1
        _mark_parent(cfg, plan, problems)
        return created, problems

    for part in order:
        dependencies = [item for item in plan.parts if item.key in part.depends_on]
        if any(item.issue == 0 for item in dependencies):
            raise SplitError(f"internal: a dependency of {part.key!r} was not created first")
        labels = _gh_labels(cfg, plan, part, dependencies)
        args = ["issue", "create", "--title", part.title, "--body", _issue_body(plan, part)]
        for label in labels:
            args += ["--label", label]
        code, stdout, stderr = _run(cfg, gh, *args)
        if code != 0:
            problems.append(
                f"created {len(created)} part(s) before `{part.key}` failed: "
                f"{(stderr or 'gh issue create failed').strip()[:300]}"
            )
            return created, problems
        number = _issue_number(stdout or "")
        if number is None:
            problems.append(
                f"`gh issue create` for {part.key!r} did not print an issue number: "
                f"{(stdout or '').strip()[:200]}"
            )
            return created, problems
        part.issue = number
        created.append(part)

    code, _, stderr = _run(cfg, gh, "issue", "edit", str(plan.parent),
                          "--add-label", cfg.queue.split_label)
    if code != 0:
        problems.append(
            f"the parts were created but #{plan.parent} was not labelled "
            f"{cfg.queue.split_label!r}: {(stderr or '').strip()[:200]}"
        )
    return created, problems


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def render_plan(plan: SplitPlan) -> str:
    header = f"# Split of #{plan.parent}"
    if plan.title:
        header += f": {plan.title}"
    lines = [header, ""]
    for index, part in enumerate(plan.ordered(), 1):
        dependencies = ", ".join(part.depends_on) or "none"
        capabilities = ", ".join(part.capabilities) or "none"
        priority = "" if part.priority is None else f", priority {part.priority}"
        lines.append(f"{index}. {part.title} [{part.key}]")
        lines.append(f"   depends on {dependencies}; capabilities {capabilities}{priority}")
        for line in part.body.strip().splitlines():
            lines.append(f"   {line}")
        lines.append("")
    if plan.open_questions:
        lines.append("Open questions")
        lines.extend(f"- {question}" for question in plan.open_questions)
        lines.append("")
    return "\n".join(lines).rstrip()


def render_created(plan: SplitPlan, problems: list[str]) -> str:
    lines = [f"Created {sum(1 for part in plan.parts if part.issue)} linked issue(s) from #{plan.parent}:"]
    for part in plan.ordered():
        if part.issue:
            lines.append(f"- #{part.issue} {part.title}")
    for problem in problems:
        lines.append(f"note: {problem}")
    return "\n".join(lines)
