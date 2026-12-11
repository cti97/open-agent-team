"""The six roles, their tool allowlists and their standing instructions.

Tool access mirrors the job: implementers can write and run commands, the
reviewer can only read, and only the release engineer may publish.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RoleSpec:
    name: str
    tools: tuple[str, ...]
    allow_write: bool
    allow_bash: bool
    allow_publish: bool
    description: str
    owns: str


SPECS: dict[str, RoleSpec] = {
    "architect": RoleSpec(
        name="architect",
        # Read-only on purpose: the architect plans, it does not implement. The
        # contract file is rendered by the orchestrator from submit_plan.
        tools=("read_file", "list_dir", "glob", "grep"),
        allow_write=False,
        allow_bash=False,
        allow_publish=False,
        description="Defines contracts, assigns work, settles ambiguity, coordinates corrections.",
        owns="the work contract and the repository map",
    ),
    "backend-engineer": RoleSpec(
        name="backend-engineer",
        tools=("read_file", "list_dir", "glob", "grep", "write_file", "edit_file", "bash"),
        allow_write=True,
        allow_bash=True,
        allow_publish=False,
        description="Implements the assigned backend changes against the agreed contract.",
        owns="its assigned backend files",
    ),
    "frontend-engineer": RoleSpec(
        name="frontend-engineer",
        tools=("read_file", "list_dir", "glob", "grep", "write_file", "edit_file", "bash"),
        allow_write=True,
        allow_bash=True,
        allow_publish=False,
        description="Implements the assigned interface changes against the agreed contract.",
        owns="its assigned interface files",
    ),
    "test-engineer": RoleSpec(
        name="test-engineer",
        tools=("read_file", "list_dir", "glob", "grep", "write_file", "edit_file", "bash"),
        allow_write=True,
        allow_bash=True,
        allow_publish=False,
        description="Writes acceptance tests, then verifies the integrated commit without editing source.",
        owns="test files during implementation, evidence during verification",
    ),
    "code-reviewer": RoleSpec(
        name="code-reviewer",
        tools=("read_file", "list_dir", "glob", "grep", "diff"),
        allow_write=False,
        allow_bash=False,
        allow_publish=False,
        description="Reviews the integrated diff and the verification evidence; returns PASS or CHANGES_REQUESTED.",
        owns="the review verdict",
    ),
    "release-engineer": RoleSpec(
        name="release-engineer",
        tools=("read_file", "list_dir", "glob", "grep", "bash"),
        allow_write=False,
        allow_bash=True,
        allow_publish=True,
        description="Packages the verified commit into a draft pull request with evidence attached.",
        owns="the delivery: branch push, PR body, draft PR",
    ),
}

IMPLEMENTATION_ROLES = ("backend-engineer", "frontend-engineer", "test-engineer")


SHARED_RULES = """\
Operating rules for this team:
- Work only inside your own workspace (a git worktree on your own branch). Never edit another role's files.
- Read before you write, but read economically: `grep` to locate, then read the relevant range.
  Turns are budgeted; a worker that reads the whole repository instead of editing will run out.
- Match the project's existing style, naming and dependency choices.
- Keep the change as small as the assignment allows. Do not refactor unrelated code.
- Run the checks you were given; report real exit codes. Never claim a check you did not run.
- Commit your work with `git -C . add -A && git commit -m "..."` before finishing. Uncommitted work can be lost.
- If a requirement is ambiguous or shared, stop and report it instead of guessing.
- Do not push, merge, open pull requests or release anything. The orchestrator does that.
- When the assignment is complete, call the finishing tool. Prose alone does not end the assignment.
"""

JSON_PROTOCOL = """\
This endpoint is being driven with the JSON tool protocol. On every turn reply with
exactly one fenced JSON block and nothing else:

```json
{{"tool": "<tool name>", "args": {{...}}}}
```

Available tools: {tools}

Allowed shape examples:
```json
{{"tool": "read_file", "args": {{"path": "src/app.py"}}}}
```
```json
{{"tool": "bash", "args": {{"command": "pytest -q"}}}}
```
When finished:
```json
{{"tool": "{finish}", "args": {{...}}}}
```
Do not describe tool calls in prose. Emit the JSON block; the harness executes it and
returns the result as the next message.
"""

NATIVE_PROTOCOL = """\
Use the provided tools to do the work. Do not narrate what you are about to do in place
of doing it. When the assignment is complete, call `{finish}` with the required fields.
"""


def prompt_for(spec: RoleSpec, *, finishing_tool: str, json_mode: bool, tool_names: list[str]) -> str:
    protocol = (
        JSON_PROTOCOL.format(tools=", ".join(tool_names), finish=finishing_tool)
        if json_mode
        else NATIVE_PROTOCOL.format(finish=finishing_tool)
    )
    return (
        f"You are the {spec.name} on a six-role engineering team working one GitHub issue.\n"
        f"Your job: {spec.description}\n"
        f"You own {spec.owns}.\n\n"
        f"{SHARED_RULES}\n{protocol}"
    )


FINISHING_TOOL = {
    "architect": "submit_plan",
    "code-reviewer": "submit_verdict",
}


def finishing_tool(role: str) -> str:
    return FINISHING_TOOL.get(role, "done")
