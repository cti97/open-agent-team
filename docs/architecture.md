# Architecture

The design goal is narrow: **let models make the decisions, never let them make the
orchestration**. A 7B model can write a function; it cannot reliably remember that it must not push,
must commit, must report its SHA, and must stop after two repair cycles. So those rules are code.

```
                 ┌──────────────────────────────────────────────┐
   CLI (oat)  ──►│ pipeline.Pipeline                            │
                 │                                              │
                 │  phase_contract ─► contract.py (validate)     │
                 │  phase_build    ─► worktree.py (isolate)      │
                 │                     agent.py  (one role)      │
                 │                     handoff.py (collect git)  │
                 │                     integrate.py (cherry-pick)│
                 │  phase_verify   ─► verify.py (checks)         │
                 │                     agent.py (test, review)   │
                 │  phase_deliver  ─► deliver.py (draft PR)      │
                 │  state.py (checkpoints, resume)               │
                 └──────────────────────────────────────────────┘
                        │                    │                │
                  providers.py          tools.py          gitutils.py
              (OpenAI-compatible,   (file/search/bash    (explicit git,
               mock, JSON protocol)  jailed per role)     no library)
```

## Module map

| Module | Responsibility | Invariant it protects |
|---|---|---|
| `config.py` | Parse `oat.toml` (stdlib `tomllib`) | Bad config fails loudly before any model call |
| `providers.py` | Chat completions over HTTP | One client for any OpenAI-compatible server; JSON protocol fallback |
| `tools.py` | read/write/edit/list/glob/grep/diff/bash | Path jail per worktree; publishing and destructive commands refused |
| `agent.py` | Tool-calling loop, budget, transcripts | Turn/cost budget shared across the run; terminal call never skips work |
| `roles.py` | Six role specs + standing instructions | Reviewer can't write, architect can't implement, workers can't publish |
| `contract.py` | Plan → contract file → validation | No work starts without criteria, owned files and acyclic dependencies |
| `worktree.py` | One worktree + branch per task | Workers never share a working tree or a branch |
| `handoff.py` | Evidence collected from git | Claims are replaced by commits, changed files and exit codes |
| `integrate.py` | Cherry-pick in dependency order | A conflict is aborted and reported, never resolved by guessing |
| `verify.py` | Deterministic checks + verdict parsing | Checks run by the harness, not reported by a model |
| `deliver.py` | PR body, push, draft PR, read-back | Publish only if clean + SHA matches + checks pass + review PASS |
| `state.py` | Checkpoints, resume, remote state ref | State is separate from verified code, survives a lost runner |
| `pipeline.py` | Phase orchestration, repair loop | Approval is bound to a commit; repair cycles are bounded |

## The contract is the whole trick

Six agents cannot coordinate through chat. They coordinate through one committed file:

```markdown
---
oat_contract: 1
issue: 123
approved: true
---
# Issue #123 — Add multiply()
## Acceptance criteria
- multiply(6, 7) == 42
## Tasks
### T1 · backend-engineer · Implement multiply()
- **Files:** app/calc.py
- **Depends on:** none
...
## Machine-readable contract
```json
{ "issue": 123, "tasks": [ ... ] }
```
```

The Architect never hand-writes Markdown: it calls `submit_plan` with JSON, the orchestrator
renders the file, validates it, and commits it. Validation rejects:

- no acceptance criteria,
- a task with no owned files,
- the same file owned by two tasks,
- dependencies on unknown tasks, or cycles,
- roles that cannot take implementation work (reviewer, release engineer, architect).

A human flips `approved: false → true` (`oat approve`). `oat run` refuses to start workers
otherwise, and the GitHub workflow refuses to run without an approved contract too.

## Phases and resume

`Checkpoint.phase` walks `start → contract → approved → build → integrated → verified → delivered`.
Each transition is saved to `.agent/state/issue-N/checkpoint.json` and pushed to
`refs/heads/ai-team/state/issue-N` as a **one-file commit built with git plumbing** (`hash-object`
→ `mktree` → `commit-tree`). That keeps metadata out of the verified branch and out of the working
tree, while making recovery independent of the runner's disk.

`--resume` continues from the recorded phase, reusing worktrees and handoffs. It never re-runs a
phase that already succeeded.

## Dependency levels

Tasks run in dependency order, not all at once:

```
level 0 (parallel)   T1 backend, T2 tests        ──► integrate
level 1 (parallel)   T3 frontend (depends on T1) ──► integrate
```

Each level starts from the integration branch tip, so dependents see their dependencies' commits,
and each level is integrated before the next starts. Independent work still runs concurrently
(`parallel_workers`).

## Verification is a two-key lock

1. **Deterministic checks** — `[project.checks]` commands run by the harness in the detached
   verification worktree. Their exit codes are the only thing the PR body quotes as "tests pass".
2. **Two judgements** — the Test Engineer exercises the acceptance criteria (write access removed),
   the Code Reviewer reads the diff and the evidence (no shell at all, just read/grep/diff).

Then the repair loop: findings are routed to the role that owns the file, repaired in a fresh
worktree from the candidate SHA, cherry-picked, and the **whole** verification runs again on the
new SHA. Approval is attached to a SHA, so a repair invalidates it.

## Failure modes the design accepts

- **Deadlock** (all remaining tasks blocked) → hard error naming the tasks.
- **Integration conflict** → abort cherry-pick, report files, stop. A human reassigns.
- **No commits from a worker** → integration reports it; nothing is fabricated.
- **Reviewer cites the wrong SHA** → the verdict is bound to the candidate, and the mismatch is
  recorded in the run notes rather than silently trusted.
- **Model runs out of turns** → the role fails with `turn limit reached`, the run stops.
