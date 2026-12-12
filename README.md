# open-agent-team

[![CI](https://github.com/cti97/open-agent-team/actions/workflows/ci.yml/badge.svg)](https://github.com/cti97/open-agent-team/actions/workflows/ci.yml)

**Six-role AI engineering team for GitHub issues, running on open-weight models.**

One issue in. A coordinated team out: an Architect decomposes it into owned tasks, implementers
work in parallel git worktrees, the orchestrator integrates their commits, a Test Engineer and a
Code Reviewer verify the *same* commit, defects go back to the responsible role, and the result
lands as a **draft PR with the evidence attached**.

No Claude Code, no Anthropic account, no vendor SDK. Every model call goes to an
**OpenAI-compatible endpoint**: Ollama, vLLM, llama.cpp's server, LM Studio, SGLang, TGI,
OpenRouter, Together, DeepInfra — whatever serves your weights.

```
   GitHub issue (#123)
          │
          ▼
   ┌──────────────┐   read-only, plans only
   │  Architect   │──► docs/work-items/issue-123.md  ──►  human approves
   └──────────────┘
          │  approved contract: acceptance criteria, owned files, dependencies
          ▼
   ┌───────────────────────────────────────────────────────┐
   │  backend-engineer    frontend-engineer   test-engineer │   parallel git worktrees
   │  (own branch)        (own branch)        (own branch)  │   one commit each, handoff
   └───────────────────────────────────────────────────────┘
          │  cherry-pick in dependency order, never guess a conflict
          ▼
   integrated candidate commit  ──►  deterministic checks (build / lint / test)
          │                              │
          │                              ▼
          │                     test-engineer exercises acceptance criteria
          ▼
   code-reviewer (read-only) ──► PASS │ CHANGES_REQUESTED ──► repair cycle (≤2)
          │
          ▼
   release-engineer packaging ──► draft PR: issue ref, diff, checks + exit codes,
                                  reviewed SHA, limitations, review instructions
```

## Why this exists

The pattern — *issue as work queue → coordinated assignments → parallel worktrees → draft PR with
test results* — was popularised for Claude Code by
[Chase's "Opus 5.5 + GitHub" course](https://x.com/0xChaseTM/status/2109980695787454803).
This repository is the same engineering discipline rebuilt for open weights, where you get:

| | Claude Code version | open-agent-team |
|---|---|---|
| Model | one vendor, one subscription | any OpenAI-compatible endpoint; mix models per role |
| Tool protocol | native tool calling only | native, or a JSON-in-text protocol for models without tools |
| Orchestration | the model decides | deterministic phases; models decide *inside* a phase |
| Cost | per seat / per token | zero for local weights; optional spend cap for hosted |
| Data | leaves your machine | stays local with Ollama / vLLM / llama.cpp (Ollama *cloud* tags are hosted) |
| Evidence | the agent's word | commits, exit codes, reviewed SHA, collected from git |

## Install

Requires Python 3.11+ and git. **No runtime dependencies** — `tomllib` is stdlib.

```bash
git clone https://github.com/cti97/open-agent-team
cd open-agent-team
python -m venv .venv && . .venv/bin/activate
pip install -e .

# or run it without installing:
python -m oat --help
```

You also want `gh` (GitHub CLI) authenticated for the repository you point it at, and a model
server (next section).

## Quickstart with local weights

```bash
ollama serve                       # or vLLM / llama.cpp / LM Studio
ollama pull qwen3-coder:30b        # any tool-calling model
# hosting it elsewhere? `model = "gpt-oss:120b-cloud"` works unchanged through the same daemon

cd /path/to/your/repo
oat init                           # writes oat.toml + .agent/ to .gitignore
```

Edit `oat.toml`:

```toml
[provider]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen3-coder:30b"
tool_mode = "native"

[project]
base_branch = "main"

[project.checks]
test = ["pytest -q"]
lint = ["ruff check ."]
```

Then check the wiring, plan, approve, run:

```bash
oat doctor                       # endpoint reachable? model present? tool calling works?
oat contract --issue 123         # Architect writes docs/work-items/issue-123.md
$EDITOR docs/work-items/issue-123.md
oat approve --issue 123          # the approval gate is a human, by design
oat run --issue 123              # build → integrate → verify → draft PR
```

Nothing is pushed and no PR is opened until the checks pass and the review returns `PASS`.
`--no-publish` stops after verification; `--yes` skips the approval gate for unattended runs.

## The queue

Label the issues the team may work (`ai-team` by default) and let workers take them:

```bash
oat queue                        # ready / blocked / claimed / resumable / escalated, with the reason
oat run --next                   # claim the next ready issue and run it
```

A claim is a **git ref creation** — `refs/heads/ai-team/claims/issue-N`. The server accepts
exactly one writer, so ten runners can start at the same second and one wins; the rest move on to
the next issue instead of doubling the work. Attempts live on their own ref
(`ai-team/counters/issue-N`), which means a crash or a different machine cannot reset the retry
ladder: `max_attempts` (3 by default) failures and the issue is labelled `ai-team/escalated` and
stops being handed out until a human runs `oat release --issue N --reset`.

A stale claim (a runner that died) expires after `claim_ttl_minutes` and is reported as `stale`;
`oat release --issue N --force` takes it back. The claim never blocks a person.

### Policy: priority, capabilities, dependencies

The default order is the lowest issue number. Every issue still carries the queue label
(`ai-team`); these policy labels are additional. Three label policies refine who runs what, without
a coordinator:

- **Priority** — set `[queue].priority_labels = ["ai-team/p0", "ai-team/p1"]`. The first matching
  label wins; an unlabelled issue goes last. `oat queue` shows a `PRIO` column for issues carrying
  one, and `next_issue`/`oat run --next` honour it. With no list configured the queue stays FIFO.
- **Capabilities** — an issue labelled `capability:python` only goes to a worker that declares
  `--capability python` (repeatable) or `OAT_CAPABILITIES=python,docker`. A worker with no
  declaration is a human/tool and may take anything; pass `--capability ""` to declare "no
  capabilities". A non-matching issue is shown as `needs-capability`, naming what is missing.
- **Dependencies** — an issue labelled `depends-on:12` stays `blocked` until #12 closes. A
  delivered draft PR is still open, so a dependent waits for the human merge, not just for the
  build. The dependency must itself be a queue issue; `oat split` labels every part for you.

The states a worker can see are `ready`, `claimed`, `stale`, `resumable`, `needs-contract`,
`needs-approval`, `needs-capability`, `blocked`, `split`, `delivered` and `escalated`.

## Splitting a release intent

`oat split --issue 123` asks the Architect to turn one release intent into 2–8 linked issues,
prints the plan, and creates nothing until you pass `--create`:

```bash
oat split --issue 123            # print the plan; nothing is filed
oat split --issue 123 --create   # file the parts and mark #123 as the umbrella
```

Code, not the model, validates the plan: unique keys, a title and a self-contained body for every
part, dependencies that name real parts, and no cycles. It files the parts in dependency order,
labels each with the queue label, its `capability:*`, its priority and the `depends-on:<n>` labels
it waits on, then marks the parent `ai-team/split` so the umbrella itself is never handed out as
work. If the planner records open questions, `--create` refuses until you resolve the intent or
pass `--force`. The planner sees the issue text only — it does not read the repository — so treat
the plan as a proposal and edit the parts before approving their contracts.

## The loop closes

A run that hides its own weaknesses is just a faster way to be wrong. `oat feedback` files what
the run recorded as issues back into the same queue:

```bash
oat feedback --issue 123            # limitations + non-blocking review findings
oat feedback --issue 123 --pr 456   # also: required checks that failed after the merge
```

Each signal becomes one request file (or `gh issue create` when `issue_source = "gh"`), is
fingerprinted, and is never filed twice: `.agent/state/issue-N/filed.json` is the ledger. A run
that changed the tests, or passed review without findings, produces work for the next lap instead
of a green checkmark that only looks clean. `queue.max_feedback_per_run` caps one bad run at three
follow-ups, so the team cannot flood its own backlog.

## Under the night shift manager

`oat node` runs one item as an [nsm](https://github.com/cti97/the-nightshift-manager) harness, so a
board can coordinate many repos and many runners while oat stays the thing that publishes:

```bash
NSM_NODE_TOKEN=… nsm agent run --board http://127.0.0.1:8081 --node <node_id> \
  --provides harness:oat --reach host --sandbox-root /srv/nsm-runs \
  --executor command --harness oat \
  --run-cmd '/srv/oat/.venv/bin/oat node --repo /srv/work/checkout'
```

The contract is nsm's `command` executor, unchanged:

| the board gives | oat does |
|---|---|
| `NSM_BRIEF_FILE` (0600, inside the run's own directory) | reads it; if the repo is file-sourced and has no request file, writes the brief as `docs/work-items/issue-<n>.request.md` |
| `NSM_TITLE` / brief naming `#123` | picks the issue (or pass `--issue`) |
| `NSM_APPROVED_ACTION` / `NSM_APPROVED_NOTE` (when the claim carries a grant) | approves the contract only if the action is `approve_contract`; a grant for another action is a refusal, and no grant at all (a lost-lease retry) fails closed |
| `NSM_ATTEMPT` > 1 | resumes from the checkpoint instead of restarting |
| `NSM_WORKDIR` | writes `NSM_USAGE.json` there — **only** when the endpoint reported usage; otherwise it writes nothing, and the board records `unknown`, never `0` |

Exit codes follow the protocol: `0` delivered, `75` a human must decide (`NSM-ESCALATE:
approve_contract | …`), anything else failed. No node token is needed, and oat never takes one.

**One coordinator at a time.** The board owns the claim; `oat node` refuses to start if an oat
queue claim exists on the same issue, because two coordinators on one item is duplicate work with
extra steps. Use `oat run --next` for a standalone fleet, `oat node` under a board.

**The grant is action-scoped.** An approval on the board names one action, so nsm exports the
`action` (and the operator's note) to a command harness instead of a bare "approved" boolean. `oat
node` compares it with `approve_contract`; an approval for `file_item`, say, is a refusal, and a
requeued item that carries no grant at all — a lost lease — escalates again. That is the fail-closed
answer, and it is why attempt count alone is never treated as permission.

**`--approve-on-retry` is a fallback for a board that cannot send the grant.** It treats `attempt >
1` as the operator's approval, but both requeue paths (a grant, a lost lease) look identical from
inside the harness; use it only when the board has no `NSM_APPROVED_ACTION` to offer. With nsm's
command executor, leave it off. If a stale lease must not approve a contract, approve the contract
out of band with `oat approve --issue N` — that commit-bound approval is what the pipeline actually
reads.

## The six roles

| Role | Tools | Can write | Job |
|---|---|---|---|
| `architect` | read, list, glob, grep | no | Decompose the issue into owned tasks, acceptance criteria, dependencies |
| `backend-engineer` | + write, edit, bash | yes | Implement the assigned backend change |
| `frontend-engineer` | + write, edit, bash | yes | Implement the assigned interface change |
| `test-engineer` | + write, edit, bash | build phase only | Write acceptance tests; later verify without editing |
| `code-reviewer` | read, list, glob, grep, diff | no | Independent review of the integrated commit |
| `release-engineer` | read + bash (publish) | no | Package the verified commit into a draft PR |

The Reviewer cannot edit. The Architect cannot implement. Workers cannot push, merge, or release.
The Test Engineer loses write access during verification. That is enforced by the tool layer, not
by prompt text.

## How the seven steps map

The course this is modelled on has seven steps. Here is where each one lives:

1. **Setup** — `oat init`, `[project.checks]`, `oat doctor`.
2. **Team** — `oat/roles.py`: six role specs, tool allowlists, standing instructions; the contract is the handoff.
3. **Isolation** — `oat/worktree.py`: one worktree + branch per task, all from one recorded SHA.
4. **Build** — `oat/pipeline.py::phase_build`: parallel batch per dependency level, then integration.
5. **Verify** — `oat/verify.py` + `phase_verify`: deterministic checks, held-out checks authored
   with the contract, then two independent judgements, then a bounded repair loop bound to the
   candidate SHA.
6. **Deliver** — `oat/deliver.py`: preflight, PR body with evidence, push, draft PR, then verify
   what GitHub actually received.
7. **Automate** — `.github/workflows/ai-team.yml` + `docs/agent-workflow.md`: checkpoints pushed
   to their own ref, resume without duplicating delivery, at most two repair cycles.

## Evidence, not vibes

Everything in the PR body is collected from the repository, not from a model's summary:

- the exact commits each role produced (`git rev-list start..head` per worktree),
- the files each role changed (`git diff --name-only`), checked against the contract's ownership,
- exit codes of the configured checks, run by the orchestrator on the integrated commit,
- the held-out checks, authored before the build and executed by the harness alone,
- the SHA the review was bound to; if the code changes, the approval is void,
- the test engineer's per-criterion evidence, saved to `.agent/state/issue-N/`.

Three green reports never add up to a green integration, so the final gate is a single commit
that was tested and reviewed as one artefact.

### Evaluation independence

Separate test and review roles are *procedural* independence: both still judge against the same
contract the builder read, so a builder that misread a criterion is graded on its own misreading.

The Architect therefore also writes 2–4 **held-out checks** while writing the contract — before a
single line of the implementation exists — as shell commands that exercise the behaviour:

```json
{"id": "H2", "name": "multiply rejects non-strings", "command": "python -c '...'", "expect_exit": 0}
```

They are stored in `refs/heads/ai-team/holdouts/issue-N` and a gitignored `.agent/holdouts/`
file, never in the contract (which is committed to the branch every worker checks out), and they
run only in verification, in the same detached checkout the checks use. `oat holdouts --issue N`
is how *you* read them. A failing holdout reaches the repair agent as a name and an exit code; the
command and its output stay in `.agent/state/`. `git fetch`, `git ls-remote` and `git archive` are
refused to every worker, because fetching that ref is the one way a builder could read the test it
is graded on.

## Commands

```
oat init                 write oat.toml, ignore .agent/
oat doctor               probe git, gh, endpoint, model, tool calling, checks
oat models               list models the endpoint serves
oat queue                what is runnable, claimed, stale or escalated — and why
oat claim --issue N      take an issue so no other worker picks it up
oat release --issue N    give it back (--force breaks a stale claim, --reset clears attempts)
oat contract --issue N   Architect drafts the contract (stops for approval)
oat approve --issue N    approve or --revoke the contract
oat run --issue N        full pipeline; --resume, --yes, --no-publish, --dry-run
oat run --next           claim the next ready issue from the queue and run it
oat feedback --issue N   file the run's limitations as issues for the queue (--pr for post-merge)
oat node --repo PATH     run one item handed over by the night shift manager (harness protocol)
oat status --issue N     print the checkpoint
oat holdouts --issue N   show the held-out checks a worker never sees
oat clean --issue N      remove agent worktrees (--state also drops checkpoints)
oat demo                 end-to-end run with a scripted model, no GPU needed
```

`oat demo` builds a throwaway repo with a failing test, a bare origin, and a stub `gh`, then runs
the whole pipeline in about two seconds. It is the fastest way to see the machinery and it is
exercised in CI.

## Configuration

See [`configs/`](configs/) for ready-made files: `ollama.toml`, `vllm.toml`, `llama-cpp.toml`,
`openrouter.toml`, and `mixed-roles.toml` (a small model for review, a big one for architecture).

Role-level overrides let you spend compute where it matters:

```toml
[roles.architect]
model = "qwen3.5-235b-a22b"     # planning needs the strongest model
max_turns = 30

[roles.code-reviewer]
model = "qwen3-coder:30b"        # review is bounded and cheap
max_turns = 20
```

Guardrails in `[limits]`: `max_repair_cycles` (default 2), `max_total_turns` (400),
`parallel_workers` (3), `bash_timeout_s`, and optional `max_cost_usd` for hosted endpoints.

One `oat.toml` can travel between a laptop, a GPU box and CI: `OAT_BASE_URL`, `OAT_MODEL`,
`OAT_TOOL_MODE` and `OAT_API_KEY` override the provider section at runtime, which is what the
workflows do instead of rewriting the file.

## Safety

- File tools are jailed to the role's worktree; absolute paths and `..` are refused.
- `git push`, `git merge`, `gh pr merge`, `gh release`, `git reset --hard`, `rm -rf /`, `sudo`,
  and `curl | sh` are refused by the shell tool. Only `release-engineer` may push, and nobody
  may merge.
- The integration checkout must be clean before and after integration; a conflicted cherry-pick
  is aborted and reported rather than resolved by guessing.
- Delivery preflight refuses to publish unless the tree is clean, `HEAD` equals the verified SHA,
  every check passed, and the review verdict is `PASS`.
- The PR is always a draft. A human merges.

## Verified on real weights

One issue, `gpt-oss:20b` on Ollama, no Claude anywhere: the Architect produced a two-task
contract, the Backend Engineer added `power()` with type validation, the Test Engineer wrote
`tests/test_power.py`, the integrated commit passed `pytest`, the Code Reviewer returned `PASS`,
and the draft PR body carried the provenance table, the reviewed SHA and the check output. The
run also surfaced two real defects that are now fixed and covered by tests: a planner that used
`owned_files` instead of `files`, and Ollama returning `500 error parsing tool call` on a
truncated generation.

With a small local model, expect to widen `max_turns` for implementers: a 20B model spent 17 of
20 turns reading before its first edit.

## Honest limits

- **Small models plan badly.** A 7B model will produce contracts with overlapping ownership or
  vague criteria; the validator rejects them, but you will see retries. Use a strong model for
  `architect` and smaller ones for scoped work.
- **Tool calling varies.** Some open models emit tool calls as prose. Set `tool_mode = "json"`
  and the harness switches to a strict fenced-JSON protocol it can parse.
- **Checks must be honest.** If `[project.checks]` is empty, verification rests on the review
  alone, and the PR body says so.
- **One issue at a time per branch.** Concurrency across issues is a repository-level concern
  (the workflow serialises runs *of the same issue*; different issues may run in parallel);
  this tool does not build a fleet.
- **Cost estimates are estimates.** `max_cost_usd` uses your configured per-million prices.

## Docs

- [`docs/vision.md`](docs/vision.md) — the factory vision, what this repo implements today, and the planning order
- [`docs/architecture.md`](docs/architecture.md) — module map, phases, the invariants each module protects
- [`docs/models.md`](docs/models.md) — endpoint recipes, the JSON tool protocol, per-role model choice, what breaks
- [`docs/agent-workflow.md`](docs/agent-workflow.md) — the unattended runbook: checkpoints, reruns, limits, escalation

## Development

```bash
pip install -e ".[dev]"
pytest -q            # tools, contract, worktrees, integration, repair loop, e2e
python -m oat demo   # full pipeline against a real throwaway repo
```

The test suite builds real repositories, real worktrees, real cherry-picks and real commits. Only
the model and the GitHub API are stubbed.

## Credits

Workflow and prompts inspired by Chase ([@0xChaseTM](https://x.com/0xChaseTM)),
["Opus 5.5 + GitHub: Build Your Own Multi-Agent Development Team"](https://x.com/0xChaseTM/status/2109980695787454803).
This implementation is independent, unaffiliated, and targets open-weight models.

MIT licensed.
