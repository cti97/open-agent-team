# The unattended runbook

This is the document the team follows when nobody is watching. It is the contract between you and
the automation: the workflow runs it, the Architect reads it, and the limits come from `oat.toml`.

## Preconditions (the workflow stops if any is false)

1. The issue has an **approved contract**: `docs/work-items/issue-<n>.md` exists on the default
   branch with `approved: true`.
2. The contract has acceptance criteria, at least one task, disjoint file ownership and no
   dependency cycle. `oat approve` refuses to write `approved: true` for a contract that fails
   validation.
3. `[project.checks]` names the commands that decide "done" for this repository.
4. The provider answers: `oat doctor` passes endpoint, model and tool-calling probes.

If the contract is missing, the run stops with exit code 2 and says how to create it. It never
invents requirements to keep moving.

## Branch and workspace rules

- Integration branch: `ai-team/issue-<n>`, created from the default branch.
- Worker branches: `ai-team/<n>/<role>/<task-id>`, one worktree each, all started from the same
  recorded SHA within a batch.
- Worktrees live under `.agent/worktrees/issue-<n>/` and are gitignored.
- The integration branch is never force-pushed. If it drifted, resume instead of resetting.
- Claims: `ai-team/claims/issue-<n>` (one ref per issue, created atomically). Counters:
  `ai-team/counters/issue-<n>`.

## Who works on what

`oat run --next` is the fleet entry point. It claims, runs, and then either releases the claim
(success) or bumps the attempt counter and releases it (failure). The claim is a ref *creation*:
`git push <sha>:refs/heads/ai-team/claims/issue-<n>` without force succeeds once, so concurrent
workers cannot both take the same issue. No coordinator, no lock file on disk.

| State (`oat queue`) | Meaning | Who moves it |
|---|---|---|
| `ready` | approved contract, nothing built, no claim | any worker (`oat run --next`) |
| `claimed` | a live claim, younger than `claim_ttl_minutes` | the holder, on finish |
| `stale` | claim older than the TTL: the runner probably died | a human (`oat release --force`) |
| `resumable` | stopped mid-run (`build`/`integrated`) | a human (`oat run --issue n --resume`) |
| `needs-contract` / `needs-approval` | not runnable yet | a human |
| `blocked` | a `depends-on:<n>` issue is still open | the dependency's merge/close |
| `needs-capability` | this worker lacks a `capability:*` the issue requires | a worker that declares it |
| `split` | umbrella (`ai-team/split`); the work is in its linked parts | a human closes it |
| `delivered` | draft PR open, waiting for merge | a human |
| `escalated` | `max_attempts` failed runs, or the label is present | a human (`oat release --reset`) |

`oat run --next --capability python` declares what this worker can build (repeatable;
`OAT_CAPABILITIES=python,docker` does the same for a fleet). With no declaration the caller is a
human/tool and may take anything; `--capability ""` is a worker that has declared no capabilities.
A dependency is satisfied by closing the issue, not by a delivered draft PR, so a part never builds
on a branch nobody accepted yet.

Mid-run states are deliberately *not* handed to another worker: a half-built integration branch is
a judgement call, not a queue item.

## Running under a board (`oat node`)

The queue above is one coordinator. If something else already coordinates (the night shift
manager, a job scheduler, a human), oat is a **worker** instead, and its own queue must stay out of
the way:

```bash
NSM_NODE_TOKEN=… nsm agent run --node <node_id> --provides harness:oat --reach host \
  --sandbox-root /srv/nsm-runs --executor command --harness oat \
  --run-cmd '/srv/oat/.venv/bin/oat node --repo /srv/work/checkout'
```

| the board gives | oat does |
|---|---|
| `NSM_BRIEF_FILE` (0600, in the run's own directory) | reads it; for a file-sourced repo with no request file, writes the brief as `docs/work-items/issue-<n>.request.md` |
| `NSM_TITLE`/brief containing `#123` (or `--issue`) | picks the issue |
| `NSM_APPROVED_ACTION` / `NSM_APPROVED_NOTE` (when the claim carries a grant) | approves only if the action is `approve_contract`; another action is a refusal, and no grant at all (a lost lease) fails closed |
| `NSM_ATTEMPT` > 1 | resumes from the checkpoint (the ref makes this machine-independent) |
| `NSM_WORKDIR` | `NSM_USAGE.json` only when the endpoint reported usage; otherwise nothing, which the board records as `unknown` |

Exit codes: `0` delivered, `75` a human must decide (`NSM-ESCALATE: approve_contract | …`), `1`
failed. No node token is read or needed.

**The grant is action-scoped.** nsm exports the action the operator approved (with their note) on
the claim that consumes the grant. `oat node` compares that action with `approve_contract`; an
approval for a different action is a refusal, not a permission, and a requeued item that carries no
grant — a lost lease — escalates again. That is the fail-closed answer. `--approve-on-retry` is a
fallback for a board that cannot send the action at all; it treats `attempt > 1` as approval, and
cannot distinguish a grant from a lost lease, so leave it off when the board exports the grant.

**Two coordinators, one item, is a bug.** `oat node` refuses to start when a live oat queue claim
exists on the issue; the reverse is a human's job (`oat release --issue N --force`).

## Checkpoints

Every phase transition writes `.agent/state/issue-<n>/checkpoint.json` and pushes a one-file
commit to `refs/heads/ai-team/state/issue-<n>`:

| Field | Meaning |
|---|---|
| `phase` | `start`, `contract`, `approved`, `build`, `integrated`, `verified`, `delivered` |
| `base_sha` | the commit the team branched from |
| `batch_start_sha` | the SHA the current worker batch started from |
| `workers` | task id → worker head SHA |
| `candidate_sha` | the commit that was tested and reviewed |
| `checks` | command + exit code + output of the deterministic checks |
| `holdouts` | held-out check id, name, exit code, pass/fail — never the command |
| `verdict` | review verdict, summary, findings |
| `delivery` | PR number, URL, draft flag, head SHA |

State is metadata, kept out of the verified branch on purpose. A rerun fetches the ref and resumes;
it does not depend on the previous runner's disk.

## Held-out checks

The contract phase also authors 2–4 hidden checks and stores them in
`refs/heads/ai-team/holdouts/issue-<n>` (local copy: `.agent/holdouts/issue-<n>.json`). They run in
verification, before the test engineer and the reviewer, in the same detached checkout.

- They are **not** in the contract file, not in any worker prompt, and not in the PR body.
- A worker's `bash` cannot `git fetch`, `git ls-remote` or `git archive`, so it cannot pull the ref.
- A failure reaches the repair agent as `a held-out check named '<name>' failed (exit N)`. The
  command and its output stay in `.agent/state/issue-<n>/holdouts-<sha>.md`.
- `oat holdouts --issue <n>` shows them to the person who approved the contract.

If the Architect authors none, the run continues but records
`no hidden holdout checks were authored; evaluation independence is not enforced` in the PR's
limitations. Treat that note as a degraded run, not a clean one.

## Rerun semantics

- `oat run --issue <n> --resume` continues from the recorded phase.
- Completed phases are not repeated. A verified candidate is not re-tested unless the code changed.
- An existing draft PR for the branch is updated, never duplicated (`gh pr list --head` first).
- Any new commit invalidates the old verification: the repair loop re-runs checks and review and
  records the new `candidate_sha`.

## Limits

From `[limits]` in `oat.toml`:

| Control | Default | Why |
|---|---|---|
| `max_repair_cycles` | 2 | stops the review/fix loop from running forever |
| `max_total_turns` | 400 | bounds model spend across every role in the run |
| `parallel_workers` | 3 | keeps a runner (and a GPU) from thrashing |
| `bash_timeout_s` | 600 | one hung command cannot eat the job |
| `max_cost_usd` | unset | optional spend ceiling for hosted endpoints |

Plus the workflow's own `timeout-minutes` and `concurrency` group.

## Escalation

The run stops and reports instead of guessing when:

- the contract is invalid or unapproved,
- two workers' commits conflict during integration (files are reported, cherry-pick aborted),
- a worker produces no commit,
- verification fails after the allowed repair cycles,
- delivery preflight fails (dirty tree, SHA mismatch, failing checks, non-PASS review),
- the provider is unreachable or the budget is exhausted.

Each of these leaves the checkpoint at the last good phase plus a report at
`.agent/state/issue-<n>/report.md`. Nothing is pushed and no PR is opened on failure.

## What the automation must never do

- merge a pull request, or mark a draft as ready for review,
- push to the default branch,
- weaken or delete tests to make a check pass,
- publish while a required check is failing, blocked, or unverified,
- continue past a conflict by picking a winner.

The end state of a successful run is exactly one thing: **a draft PR whose body carries the
verified SHA, the checks and their exit codes, and the review verdict.** A human decides what
happens next.
