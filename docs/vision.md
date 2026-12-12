# Vision

*The system this repository is one lap of. Verified against `main` on 2026-12-12 — every
"done" below cites the code that implements it.*

## One line

A closed operating system in which release intent, independent evaluation, parallel execution,
and feedback form one system — agents supply throughput, humans own direction, acceptance, and
escalation.

## The factory loop

GitHub issues are the input; a human-accepted merge is the delivery output. The team's own output
is an evidence-bound **draft PR** — merging stays with a person, by design. Many laps, one issue
per lap:

1. **Split + queue** — owner + planning agent turn release intent (outcome, scope, exclusions)
   into approved, linked, dependency-ordered issues.
2. **Pick + claim** — one issue per worker, isolated work.
3. **Build** — ship simple or full ship; open/update a PR.
4. **App validation** — user workflows, hidden holdouts, revision evidence.
5. **Code review** — review evidence, approve or return, protected paths.
6. **Merge + output** — reviewed revision, required CI green, merged PR.

## The four load-bearing ideas

1. **Evaluation independence** — holdout scenarios are authored up front and kept outside builder
   context: used to test, never to build. The builder can't see or write the test it's graded on.
2. **Bounded failure** — retries are budgeted, not infinite: 3 failed tries → ask owner; 2 review
   send-backs max → escalate. Escalation is a designed path, and rework must carry evidence.
3. **Parallelism through isolation** — exclusive claims, durable counters, isolated workspaces,
   integration checks let many workers run without stepping on each other.
4. **Closed feedback** — staging feedback becomes new issues and re-enters the same loop. The
   system is a cycle that feeds itself, not a linear pipeline.

## The human layer

Humans are not workers. Owner sets intent, approves the issue split, answers questions, resolves
exhausted retry budgets; manager reviews the wider system. The release tail is human-gated:
Staging (owner tests integrated release) → Accept + promote (explicit acceptance; promote the
tested artifact) → Production (release when accepted; health checks and rollback ownership).
Nothing ships that hasn't been accepted.

## Distilled principle

Agents build in parallel, in isolation, against approved scope; an independent evaluation grades
them with evidence; failure is budgeted and escalates to a human; humans own intent, acceptance,
and the veto; and every shipped loop feeds the next lap of the same factory.

---

## Status in this repository

| Vision element | Status | Where it lives / what is missing |
|---|---|---|
| Split + queue (approved contract, dependency order) | **Done** | `oat/contract.py` + `phase_contract`: the Architect drafts a contract with disjoint file ownership, validated dependency order, and an approval gate (`oat approve`). `oat/queue.py` lists open `ai-team` issues with a reason per issue. `oat split --issue N [--create]` turns one release intent into 2–8 linked issues: the Architect proposes the parts, code validates unique keys, titles, bodies, real dependencies and an acyclic graph, files them in dependency order with `depends-on:<n>` labels, and marks the umbrella `ai-team/split`. Still one level: a part is not re-split, the planner sees only the intent text, and a dependency is satisfied by closing the issue. |
| Pick + claim | **Done** | `oat/queue.py`: the claim is a ref *creation* (`refs/heads/ai-team/claims/issue-N`), which the server grants to one writer only — no coordinator and no check-then-write race (`tests/test_queue.py::test_ref_creation_is_atomic_even_without_the_precheck`). Stale claims expire and are reported; a human can force-release. |
| Build (parallel, isolated) | **Done** | `phase_build`: parallel batches per dependency level, one worktree + branch per task from a single recorded SHA (`oat/worktree.py`), cherry-pick integration that aborts on conflict instead of guessing (`oat/integrate.py`). |
| App validation (hidden holdouts) | **Done** | `oat/holdouts.py`: the Architect authors 2–4 shell checks with the contract, stored in `refs/heads/ai-team/holdouts/issue-N` + a gitignored local file, never rendered into the contract. `phase_verify` runs them in the detached checkout; a failure reaches repair as a name and exit code only. Remaining gap: the criteria still originate from the same Architect, so a wrong criterion is a wrong holdout — a human approving the contract is the check on that. |
| Code review (evidence-bound) | **Done** | `oat/verify.py::_review`: read-only reviewer, verdict bound to the candidate SHA (a cited mismatch is flagged), findings routed to the owning role (`route_findings`). |
| Merge + output | **Done (conservative by design)** | `oat/deliver.py`: preflight (clean tree, HEAD == verified SHA, checks green, verdict PASS) → evidence PR body → `gh pr create --draft` → re-verify what GitHub actually received (`isDraft`, `headRefOid`, base). The team never merges; the human merge is the acceptance gate. |
| Bounded failure | **Partial** | Repair cycles are capped at `[limits].max_repair_cycles` (default 2), bound to the candidate SHA, with an escalation report on exhaustion. Across runs, `oat/queue.py` keeps a durable attempt counter on `refs/heads/ai-team/counters/issue-N` and labels `ai-team/escalated` at `[queue].max_attempts`. Missing: a per-*task* retry ladder inside one run (a build failure still aborts immediately). |
| Parallelism through isolation (fleet) | **Done (claims + policy)** | Isolation is per task (worktrees); a fleet is safe because the claim is atomic and the counters are remote. `.github/workflows/ai-team-queue.yml` runs two shards that race on purpose. Distribution policy is label-driven: `queue.priority_labels` orders the ready set, `capability:*` labels filter by worker (`--capability` / `OAT_CAPABILITIES`), and `depends-on:<n>` keeps a dependent blocked until its dependency closes. Missing: cost- or load-aware scheduling; the labels are still set by a human. |
| Closed feedback | **Done (post-merge is explicit)** | `oat/feedback.py` + `oat feedback --issue N`: the run's recorded limitations and its non-blocking review findings become request files (`gh issue create` in gh mode), fingerprinted against `.agent/state/issue-N/filed.json` so nothing is filed twice, capped by `queue.max_feedback_per_run`. `--pr N` adds required checks that failed on the merge commit. Staging feedback has no automatic ingest yet — it arrives as an issue like any other. |
| A node of a coordination board | **Done (proved against a live board)** | `oat/node.py` + `oat node --repo PATH` implements nsm's harness protocol: reads `NSM_BRIEF_FILE`/`NSM_TITLE`/`NSM_ATTEMPT` and the action-scoped grant (`NSM_APPROVED_ACTION`/`NSM_APPROVED_NOTE`), exits `0` / `75` (`NSM-ESCALATE: approve_contract \| …`) / `1`, writes `NSM_USAGE.json` only when the endpoint reported usage, and refuses to start under a live oat queue claim. Proved with a real `nsm` manager and agent: item → exit 75 → `action: approve_contract` in `/admin/approvals` → approval → attempt 2 resumes → `done`, `runs` = `(escalated, unknown)` then `(ok, unknown)`. Evidence and the three defects the proof found: `docs/proofs/2026-12-12-nsm-pairing.md`. |
| Release tail (staging → accept + promote → production) | **Delegated** | The pipeline stops at the draft PR. Promotion is not oat's to own: under `oat node` the board's approvals, watches and canaries are the release gate, and a second gate here would mean two authorities over one fleet. A standalone deployment stage remains out of scope. |

## Verified README claims

Checked against the code on 2026-12-12 (210 tests pass; `oat demo` runs end-to-end in ~1.7s):

| Claim | Verdict | Evidence |
|---|---|---|
| Six roles, tool allowlists, standing instructions | ✅ | `oat/roles.py`: architect read-only, reviewer read-only + diff, only release-engineer may publish; role specs override call-site flags. |
| One worktree + branch per task, all from one recorded SHA | ✅ | `oat/worktree.py` `create(start_sha)`; `phase_build` records `batch_start_sha`. |
| Parallel batch per dependency level, then integration | ✅ | `oat/pipeline.py` `phase_build`: ready-set by dependencies, `ThreadPoolExecutor`, cherry-pick in dependency order. |
| Deterministic checks + two independent judgements + repair loop bound to candidate SHA | ✅ | `oat/verify.py` `run_checks` (real subprocess, exit codes); test-engineer runs `allow_write=False` and dirt is reverted; repair loop raises at `max_repairs`. |
| Repair cycles ≤ 2 | ✅ | `oat/config.py` `Limits.max_repair_cycles = 2`, enforced in `phase_verify`. |
| Held-out checks authored before the build, invisible to builders | ✅ | `oat/holdouts.py`: authored in `phase_contract` from the issue text, stored in `.agent/holdouts/` + `refs/heads/ai-team/holdouts/issue-N`, never rendered into the contract (`tests/test_holdouts.py` asserts it), run in `phase_verify`; repair sees a name and exit code only; `git fetch`/`ls-remote`/`archive` refused to workers. |
| A malformed held-out check cannot grade (or blame) the build | ✅ | `holdouts.malformed_reason`: exit 127 or a `SyntaxError` whose last traceback frame is `<string>` stops the run as a contract defect; a project-side `SyntaxError` still routes a repair. |
| Evidence collected from git, not the model's word | ✅ | `git diff --name-only` + `git rev-list` (`oat/gitutils.py`), ownership check via `ownership_violations`, per-criterion evidence in `.agent/state/issue-N/`. |
| Deliver: preflight → evidence PR body → push → draft PR → verify what GitHub received | ✅ | `oat/deliver.py`: `gh pr create --draft`, then `gh pr view` re-checks `isDraft` / `headRefOid` / base. |
| Checkpoints on their own ref; resume without duplicating delivery | ✅ | `oat/state.py`: git plumbing pushes `refs/heads/ai-team/state/issue-N`; `create_or_update_pr` edits an existing PR instead of duplicating. |
| Honest limits (empty checks → PR says so; cost is an estimate) | ✅ | Notes flow into the PR body's limitations section; `Budget.cost()` uses configured per-Mtok prices. |
| Tests: real repos/worktrees/cherry-picks, only model + GitHub stubbed | ✅ | `tests/` build real repositories with `MockProvider` and a stub `gh`. |

## Corrections applied to this doc set

- The factory loop originally read *"merged pull requests are the delivery output"*. The
  implementation stops at a draft PR and a human merge — stricter than the original line.
  Corrected above: the team's output is an evidence-bound draft PR; acceptance is the human's.
- The README's "Honest limits" said the workflow *serialises runs*. The concurrency group is
  per-issue (`ai-team-<issue>`), so different issues can run in parallel; what is serialised is
  runs of the *same* issue. README corrected.

## Planning order

The seams for the next steps already exist in the codebase:

1. ✅ **The lap** (done, verified): contract → parallel build → SHA-bound verify → evidence
   draft PR, with checkpoints and resume.
2. ✅ **Holdout evaluation** (done, verified): the Architect authors hidden checks with the
   contract; they live on their own ref and a gitignored directory, run only in verification, and
   reach a repair agent as a name and exit code. `phase_verify`'s detached worktree was the seam,
   as predicted. What remains is the *human* half: approving a contract also approves its holdouts
   (`oat holdouts --issue N`), and a criterion that is wrong in the contract is wrong in the check.
3. ✅ **Queue + claims across issues** (done, verified): `oat queue` / `oat run --next`, an atomic
   claim per issue on its own ref, a durable attempt counter, and escalation at the cap. Policy is
   implemented too: `queue.priority_labels` orders the ready set, `--capability`/`OAT_CAPABILITIES`
   filters by what a worker can build, `depends-on:<n>` keeps a dependent blocked until its
   dependency closes, and `oat split --issue N [--create]` turns one intent into 2–8 linked,
   dependency-ordered issues and marks the umbrella. Still one level, and the planner sees only the
   intent text; neither is needed for the loop to be safe. The end-to-end queue policy run is in
   `docs/proofs/2026-12-12-queue-policy-proof.md`.
4. ✅ **Closed feedback** (done, verified): `oat feedback --issue N` turns the run's own
   limitations and its non-blocking review findings into issues that the queue already offers,
   fingerprinted so nothing is filed twice; `--pr N` adds the required checks that failed after
   the merge. What remains is the ingest for staging signals: today a failing staging run reaches
   the queue only because a person files it.
5. **Release tail** — deliberately delegated. A promotion gate belongs to whatever already owns
   the fleet's decisions; the pairing this repo ships is `oat node` under the night shift manager,
   whose approvals, watches and canaries are the release gate. Building a second one here would
   give one fleet two authorities. What oat owes that pairing is evidence and a clean exit code,
   and both exist.

## Positioning

The pattern — issue as work queue → coordinated assignments → parallel worktrees → draft PR with
test results — was popularised for Claude Code by
[Chase's "Opus 5.5 + GitHub" course](https://x.com/0xChaseTM/status/2109980695787454803). This
repository is the same engineering discipline rebuilt for open weights. The wider
"software factory" family
([cbeeswax](https://github.com/cbeeswax/software-factory),
[addyosmani](https://github.com/addyosmani/factory),
[Hangar](https://github.com/timoknapp/hangar),
[Factory.ai](https://factory.ai/news/software-factory),
[Vercel's ai-sdk-factory](https://vercel.com/blog/building-a-software-factory-for-ai-sdk))
covers the same loop at varying maturity; none of them closes the full release tail either. The
holdout literature ([SpecBench](https://arxiv.org/html/2605.21384),
[holdout test suites](https://specstory.com/learning/verification/holdout-tests)) names the
evaluation-independence gap that step 2 of the planning order exists to close.