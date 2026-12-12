# Proof: oat runs as a night shift manager harness

**Date:** 2026-12-12 · **Manager:** `the-nightshift-manager` @ `ab3c331` (working tree, M8 shipped) ·
**Harness:** `oat node` @ `fa5f73c` + this change

The claim under test: a board can coordinate, gate and record while oat publishes — without a
second coordinator and without lying about what the run cost.

## What was run

`nsm manager serve` on `127.0.0.1:8131` with a throwaway database, the skill's `fake-openai.py` on
`:8132` (so placement has a model row), one node registered as an executor, and a real
`nsm agent run --executor command --harness oat --run-cmd 'oat node --repo <checkout> --approve-on-retry'`.
One item was filed the way an operator files work:

```json
{"title": "#1 add multiply", "brief": "The calculator has no multiply(); add it with input validation.", "needs": ["agentic"]}
```

## Step → observation

| step | observation |
|---|---|
| item filed | `queued` → claimed on the agent's first poll; run 1 attempt 1 |
| oat reaches the contract gate | process exits **75**, stdout carries `NSM-ESCALATE: approve_contract \| contract for issue #1 needs approval: …` |
| the board parses it | `GET /admin/approvals` → `action: approve_contract`, reason = the rest of oat's line |
| operator approves | `POST /admin/approvals/<item>` → 200; the item is requeued |
| next claim | attempt 2, `prior_checkpoint` picked up, run resumes at `contract` with the board's approval |
| outcome | item `done`; `gh pr create` called; PR body carries the held-out checks table |
| ledger | `runs: (1, escalated, unknown, 0, 0, 0.0), (2, ok, unknown, 0, 0, 0.0)` |

## What needed fixing during the proof, and why

1. **Placement needs an endpoint and a model, even for a command harness.** `Eligible` refuses an
   `agentic` item whose model lacks `features: ["tools"]`; with no model at all the item shows
   `no eligible candidate for [agentic]` and nothing is ever claimed. The harness brings its own
   model, but the board's placement is still `node × model`.
2. **A command harness cannot see the board's approval.** nsm injects the grant into its built-in
   executor's brief (`userBrief`); `CommandExecutor` passes only `NSM_ITEM_ID`, `NSM_RUN_ID`,
   `NSM_TITLE`, `NSM_ATTEMPT`, `NSM_WORKDIR`, `NSM_BRIEF_FILE`. So attempt 2 escalated *again* —
   an approve → escalate → approve loop. `oat node --approve-on-retry` is the operator's opt-in
   that a requeued item carries its approval; without it oat fails closed. The flag cannot
   distinguish a grant from a lost lease, which is recorded in the README rather than hidden.
3. **`NSM_USAGE.json` was never written**, and that is the correct outcome: the scripted model
   reports no usage, so the board recorded `unknown` rather than `reported, 0`. A harness that
   wrote zeros would have made the day look free — the exact lie M8's Rule 2 exists to prevent.

## Not observed by hand

- The browser approvals page (the CLI's `approvals`/`approve` path was exercised through the HTTP
  API; the page is the same route with Basic auth).
- A lost-lease retry: proving that a stale lease is indistinguishable from a grant from inside the
  harness would need a 300 s reaper window. The code path is `attempt > 1`, and the flag's
  documentation states the tradeoff instead of testing it.
- Real spend: both runs are `unknown`, so `cost_estimate` stays 0 by design.

## Follow-up (2026-12-12, same day): the grant is visible

The gap in finding 2 was fixed on the board side the same day. nsm's command executor now exports
`NSM_APPROVED_ACTION` and `NSM_APPROVED_NOTE` on the claim that consumes a grant — the action, not
a bare boolean, because a grant names exactly one action. `oat node` compares the action with
`approve_contract`; a grant for another action is a refusal, and a claim with no grant at all (a
lost lease) fails closed. `--approve-on-retry` stays as a fallback for a board that cannot send the
action, but under nsm it is no longer needed; the two requeue paths no longer look identical from
inside the harness. The live confirmation is in the nsm repo's
`docs/superpowers/proofs/2026-12-12-oat-node-harness-proof.md`: attempt 1 parked, the operator
approved, attempt 2 printed `approval=approve_contract note=approved in the proof` and finished
`done`, with both runs recorded `unknown`.
