"""Tool layer: file access, search, diffs and a guarded shell, jailed to a worktree.

Two rules make six concurrent models safe to run:

* every path resolves inside the worktree the role was given;
* destructive or publishing git commands are refused unless the role is allowed
  to publish, and merging is refused for everyone (a human merges).
"""

from __future__ import annotations

import fnmatch
import inspect
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MAX_FILE_BYTES = 400_000
SKIP_DIRS = {".git", ".agent", ".venv", "node_modules", "__pycache__", ".pytest_cache"}

#: (pattern, label) — matched against the command string, case-insensitively.
FORBIDDEN_COMMANDS: list[tuple[str, str]] = [
    (r"\bgit\s+push\b", "git push"),
    (r"\bgit\s+merge\b", "git merge"),
    (r"\bgh\s+pr\s+(merge|close|reopen)\b", "gh pr merge/close"),
    (r"\bgh\s+release\b", "gh release"),
    (r"\bgit\s+reset\s+--hard\b", "git reset --hard"),
    # Reading the holdout ref would turn a hidden acceptance check back into a
    # visible one, so fetching refs is not a worker capability.
    (r"\bgit\s+fetch\b", "git fetch"),
    (r"\bgit\s+ls-remote\b", "git ls-remote"),
    (r"\bgit\s+archive\b", "git archive"),
    (r"\bgit\s+checkout\s+--\s+\.", "discarding working changes"),
    (r"\bgit\s+clean\s+-[a-zA-Z]*[fx]", "git clean"),
    (r"\bgit\s+worktree\s+(remove|prune)\b", "git worktree removal"),
    (r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(/|\$HOME|~)(\s|$)", "rm of home or root"),
    (r"\bsudo\b", "sudo"),
    (r"\bshutdown\b|\breboot\b", "shutdown"),
    (r"\bcurl\b[^|;&]*\|\s*(ba|z)?sh\b", "piping downloads into a shell"),
]

PUBLISH_ONLY = {"git push", "gh pr merge/close", "gh pr create"}


class ToolError(RuntimeError):
    pass


@dataclass
class ToolContext:
    root: Path
    role: str
    allow_write: bool = True
    allow_bash: bool = True
    allow_publish: bool = False
    bash_timeout_s: int = 600
    max_output: int = 16_000
    git_identity: tuple[str, str] = ("open-agent-team", "agent@localhost")
    _git_env_cache: dict[str, str] | None = field(default=None, repr=False)

    # -- helpers ---------------------------------------------------------- #
    def git_env(self) -> dict[str, str]:
        env = dict(os.environ)
        name, email = self.git_identity
        env.update(
            {
                "GIT_AUTHOR_NAME": name,
                "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name,
                "GIT_COMMITTER_EMAIL": email,
                "GIT_TERMINAL_PROMPT": "0",
                "OAT_ROLE": self.role,
            }
        )
        return env

    def resolve(self, path: str) -> Path:
        if path is None or str(path).strip() == "":
            path = "."  # models routinely send "" for "the workspace root"
        candidate = Path(path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
        else:
            resolved = (self.root / candidate).resolve()
        root = self.root.resolve()
        if resolved != root and root not in resolved.parents:
            raise ToolError(f"path escapes the workspace: {path}")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.root.resolve()))
        except ValueError:  # pragma: no cover - resolve() already guards this
            return str(path)


@dataclass
class ToolResult:
    content: str
    is_error: bool = False


def _clip(text: str, limit: int, label: str = "output") -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    return f"{head}\n... [{len(text) - limit} chars of {label} omitted] ...\n{tail}"


def _read_text(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ToolError(f"file is larger than {MAX_FILE_BYTES} bytes; use grep or read a slice")
    data = path.read_bytes()
    if b"\x00" in data[:2048]:
        raise ToolError("file looks binary")
    return data.decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# Tool implementations
# --------------------------------------------------------------------------- #


def read_file(ctx: ToolContext, path: str, start_line: int = 1, max_lines: int = 400) -> str:
    target = ctx.resolve(path)
    if target.is_dir():
        raise ToolError(f"{path} is a directory; use list_dir")
    if not target.exists():
        raise ToolError(f"no such file: {path}")
    lines = _read_text(target).splitlines()
    start = max(1, int(start_line))
    window = lines[start - 1 : start - 1 + max(1, int(max_lines))]
    numbered = "\n".join(f"{start + i:>5}| {line}" for i, line in enumerate(window))
    suffix = ""
    remaining = len(lines) - (start - 1 + len(window))
    if remaining > 0:
        suffix = f"\n... {remaining} more line(s); call read_file with start_line={start + len(window)}"
    return numbered + suffix


def write_file(ctx: ToolContext, path: str, content: str) -> str:
    if not ctx.allow_write:
        raise ToolError(f"{ctx.role} may not write files")
    target = ctx.resolve(path)
    if target.is_dir():
        raise ToolError(f"{path} is a directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {ctx.rel(target)}"


def edit_file(ctx: ToolContext, path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    if not ctx.allow_write:
        raise ToolError(f"{ctx.role} may not write files")
    target = ctx.resolve(path)
    if not target.exists():
        raise ToolError(f"no such file: {path}")
    text = _read_text(target)
    count = text.count(old_string)
    if count == 0:
        raise ToolError("old_string not found; read the file and copy the exact text")
    if count > 1 and not replace_all:
        raise ToolError(f"old_string appears {count} times; add context or set replace_all")
    updated = text.replace(old_string, new_string) if replace_all else text.replace(old_string, new_string, 1)
    target.write_text(updated, encoding="utf-8")
    return f"edited {ctx.rel(target)} ({count if replace_all else 1} replacement(s))"


def list_dir(ctx: ToolContext, path: str = ".") -> str:
    target = ctx.resolve(path)
    if not target.exists():
        raise ToolError(f"no such directory: {path}")
    if not target.is_dir():
        return read_file(ctx, path)
    entries = []
    for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name)):
        if child.name in SKIP_DIRS:
            continue
        entries.append(f"{child.name}/" if child.is_dir() else f"{child.name}  ({child.stat().st_size} B)")
    return "\n".join(entries[:400]) or "(empty)"


def glob_files(ctx: ToolContext, pattern: str, limit: int = 200) -> str:
    if pattern.startswith("/") or ".." in Path(pattern).parts:
        raise ToolError("pattern must be relative to the workspace")
    matches = []
    for path in ctx.root.glob(pattern):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        matches.append(ctx.rel(path) + ("/" if path.is_dir() else ""))
        if len(matches) >= limit:
            break
    return "\n".join(sorted(matches)) or "(no matches)"


def grep(ctx: ToolContext, pattern: str, path: str = ".", file_glob: str | None = None,
         max_results: int = 100) -> str:
    root = ctx.resolve(path)
    try:
        regex = re.compile(pattern)
    except re.error:
        regex = re.compile(re.escape(pattern))
    hits: list[str] = []
    targets = [root] if root.is_file() else [
        p for p in root.rglob("*")
        if p.is_file() and not any(part in SKIP_DIRS for part in p.parts)
    ]
    for file in targets:
        if file_glob and not fnmatch.fnmatch(file.name, file_glob):
            continue
        try:
            if file.stat().st_size > MAX_FILE_BYTES:
                continue
            text = _read_text(file)
        except (ToolError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append(f"{ctx.rel(file)}:{number}: {line.strip()[:200]}")
                if len(hits) >= max_results:
                    return "\n".join(hits) + f"\n... stopped at {max_results} hits"
    return "\n".join(hits) or "(no matches)"


def diff(ctx: ToolContext, base: str = "HEAD", path: str | None = None, max_chars: int = 60_000) -> str:
    args = ["git", "diff", "--no-color", base]
    if path:
        args += ["--", path]
    proc = subprocess.run(args, cwd=ctx.root, capture_output=True, text=True, timeout=120,
                          env=ctx.git_env())
    if proc.returncode != 0:
        raise ToolError(proc.stderr.strip() or "git diff failed")
    stat = subprocess.run(["git", "diff", "--stat", base], cwd=ctx.root, capture_output=True,
                          text=True, timeout=120, env=ctx.git_env()).stdout
    return _clip(stat + "\n" + proc.stdout, max_chars, "diff")


def bash(ctx: ToolContext, command: str, timeout_s: int | None = None) -> str:
    if not ctx.allow_bash:
        raise ToolError(f"{ctx.role} may not run shell commands")
    lowered = command.lower()
    for pattern, label in FORBIDDEN_COMMANDS:
        if re.search(pattern, lowered) and not (label in PUBLISH_ONLY and ctx.allow_publish):
            raise ToolError(
                f"refused: `{label}` is not available to {ctx.role}. "
                "The orchestrator performs publishing and integration."
            )
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=ctx.root,
            capture_output=True,
            text=True,
            timeout=timeout_s or ctx.bash_timeout_s,
            env=ctx.git_env(),
        )
    except subprocess.TimeoutExpired:
        return f"exit_code: 124\ncommand timed out after {timeout_s or ctx.bash_timeout_s}s"
    output = (proc.stdout or "") + (proc.stderr or "")
    return _clip(f"exit_code: {proc.returncode}\n{output.strip() or '(no output)'}", ctx.max_output)


HANDLERS: dict[str, Callable[..., str]] = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "list_dir": list_dir,
    "glob": glob_files,
    "grep": grep,
    "diff": diff,
    "bash": bash,
}


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #

_SCHEMAS: dict[str, dict[str, Any]] = {
    "read_file": {
        "description": "Read a UTF-8 text file with line numbers. Relative paths only.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "description": "1-based first line"},
                "max_lines": {"type": "integer", "description": "default 400"},
            },
            "required": ["path"],
        },
    },
    "write_file": {
        "description": "Create or overwrite a file. Use for new files and full rewrites.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    "edit_file": {
        "description": "Replace an exact snippet in a file. Copy the snippet verbatim from read_file.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
                "replace_all": {"type": "boolean"},
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    "list_dir": {
        "description": "List a directory (files with sizes, directories with a trailing slash).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": []},
    },
    "glob": {
        "description": "Find files by glob pattern, e.g. '**/*.py'.",
        "parameters": {
            "type": "object",
            "properties": {"pattern": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["pattern"],
        },
    },
    "grep": {
        "description": "Regex search across the workspace. Returns file:line: text.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "file_glob": {"type": "string"},
                "max_results": {"type": "integer"},
            },
            "required": ["pattern"],
        },
    },
    "diff": {
        "description": "Show the git diff against a base revision (stat + patch).",
        "parameters": {
            "type": "object",
            "properties": {"base": {"type": "string"}, "path": {"type": "string"}},
            "required": [],
        },
    },
    "bash": {
        "description": (
            "Run a shell command in the workspace. Publishing, merging and destructive git "
            "commands are refused. Returns exit code and combined output."
        ),
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}, "timeout_s": {"type": "integer"}},
            "required": ["command"],
        },
    },
}


def terminal_schemas(role: str) -> list[dict[str, Any]]:
    """Role-specific termination tools that hand structured data back to the orchestrator."""
    if role == "architect":
        return [
            {
                "name": "submit_plan",
                "description": (
                    "Finish by submitting the work contract as structured JSON. "
                    "Every task must name its role, owned files, dependencies and checks."
                ),
                "parameters": _PLAN_SCHEMA,
            }
        ]
    if role == "code-reviewer":
        return [
            {
                "name": "submit_verdict",
                "description": "Finish by submitting PASS or CHANGES_REQUESTED with findings.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "verdict": {"type": "string", "enum": ["PASS", "CHANGES_REQUESTED"]},
                        "reviewed_sha": {"type": "string"},
                        "summary": {"type": "string"},
                        "findings": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "file": {"type": "string"},
                                    "problem": {"type": "string"},
                                    "consequence": {"type": "string"},
                                    "required_fix": {"type": "string"},
                                    "owner": {"type": "string"},
                                },
                                "required": ["file", "problem", "required_fix"],
                            },
                        },
                    },
                    "required": ["verdict", "summary"],
                },
            }
        ]
    return [
        {
            "name": "done",
            "description": "Finish your assignment. Summarize what you changed and what you verified.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "blockers": {"type": "array", "items": {"type": "string"}},
                    "checks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "command": {"type": "string"},
                                "exit_code": {"type": "integer"},
                            },
                        },
                    },
                },
                "required": ["summary"],
            },
        }
    ]


_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "issue": {"type": "integer"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
        "shared_contracts": {"type": "array", "items": {"type": "string"}},
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "role": {"type": "string"},
                    "title": {"type": "string"},
                    "brief": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                    "checks": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "role", "title", "brief", "files"],
            },
        },
        "open_questions": {"type": "array", "items": {"type": "string"}},
        "holdouts": {
            "type": "array",
            "description": (
                "Hidden acceptance checks, authored now and never shown to the engineers. "
                "Each is a shell command run against the finished build in a clean checkout."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "command": {"type": "string"},
                    "expect_exit": {"type": "integer"},
                    "expect_stdout": {"type": "string"},
                },
                "required": ["name", "command"],
            },
        },
    },
    "required": ["title", "acceptance_criteria", "tasks"],
}


def schema_for(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, **_SCHEMAS[name]}}


def tool_specs(role: str, names: list[str]) -> list[dict[str, Any]]:
    specs = [schema_for(name) for name in names if name in _SCHEMAS]
    return specs + [{"type": "function", "function": spec} for spec in terminal_schemas(role)]


def dispatch(ctx: ToolContext, name: str, args: dict[str, Any]) -> ToolResult:
    handler = HANDLERS.get(name)
    if handler is None:
        return ToolResult(f"unknown tool: {name}", is_error=True)
    # Models add helpful extras (`depth`, `recursive`, `encoding`). Ignoring them costs
    # nothing; rejecting them costs a turn and teaches the model nothing.
    allowed = {key for key in inspect.signature(handler).parameters if key != "ctx"}
    filtered = {key: value for key, value in dict(args or {}).items() if key in allowed}
    try:
        return ToolResult(handler(ctx, **filtered))
    except TypeError as exc:
        return ToolResult(f"bad arguments for {name}: {exc}", is_error=True)
    except ToolError as exc:
        return ToolResult(f"error: {exc}", is_error=True)
    except subprocess.SubprocessError as exc:
        return ToolResult(f"error: {exc}", is_error=True)


def summarize_args(name: str, args: dict[str, Any], limit: int = 120) -> str:
    if name == "bash":
        return _clip(str(args.get("command", "")), limit)
    if name == "write_file":
        return f"{args.get('path')} ({len(str(args.get('content', '')))} chars)"
    try:
        return _clip(json.dumps(args, ensure_ascii=False), limit)
    except (TypeError, ValueError):  # pragma: no cover
        return str(args)[:limit]
