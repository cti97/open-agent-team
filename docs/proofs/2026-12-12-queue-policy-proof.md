# Queue policy against a real repository

Run on 2026-12-12 against `oat` from `main` plus the policy work, on a throwaway
repository built by `oat.demo.build_demo_repo` (real git, real commits). The issue source is
`file`, so GitHub is not involved; the Architect is a scripted `MockProvider` returning one plan.
The queue, split validation, file writing and queue inspection are the real code.

## The scenario

One release intent (`docs/work-items/issue-1.request.md`) is split into two parts:

- `api` — “Add the API”, requires `capability:python`
- `ui` — “Add the UI”, depends on `api`

```sh
oat split --issue 1 --create
```

The Architect is asked with the issue text only. The plan is code-validated, then filed in
dependency order; `api` becomes #2 and `ui` #3, with `Part of #1`, `Depends on #2`, and the
machine-readable markers that the file queue reads.

## Step → observation

| step | observation |
|---|---|
| `split --issue 1 --create` | `Created 2 linked issue(s) from #1: #2 Add the API, #3 Add the UI` |
| `oat queue` | #1 `split` (umbrella), #2 and #3 `needs-contract` |
| write approved contracts for #2 and #3 | #2 `ready`; #3 `blocked — depends on #2; it is still open` |
| `oat queue --capability docker` | #2 `needs-capability — requires python; this worker lacks python`; #3 stays `blocked` |
| `oat queue --capability python` | #2 `ready`; #3 `blocked` |
| remove #2 (the dependency closes) | #3 `ready`; #1 remains `split` |

Every line above is real CLI output from the run, not a description of intended output.
`oat queue` prints `0 ready` when only the docker worker looks at a python-only part, which is the
point: an unclaimed issue that a worker cannot build is not offered to it.

## What the proof found

1. **The umbrella does not get handed out.** `split_label` is checked before every other state, so
   #1 never becomes `ready` even though it has no contract and no claim. A queue that offered the
   parent would re-implement the parts it just created.
2. **A dependency is satisfied by closing the issue, not by delivering a draft PR.** #3 stayed
   blocked after #2 was built and its contract approved because #2 was still open. Removing the
   dependency (the file-mode equivalent of merging/closing it) unblocked #3 on the next inspection.
   That is the conservative reading: a delivered part is still an unmerged branch.
3. **Capability is a state, not a silent skip.** A docker-only worker sees the python part as
   `needs-capability` with the missing name, instead of an empty queue or a claim it cannot service.
4. **The split is written as data.** The dependency is both prose (`Depends on #2`) and a marker
   (`<!-- oat:depends-on 2 -->`), so a human and the queue read the same edge. The parent gets
   `<!-- oat:split-parent -->` (gh mode uses the `ai-team/split` label instead).

## What this proof does not show

- **No real model.** The Architect is a scripted provider; the split prompt and the model's
  judgement are not exercised. A real model can return a plan that validates and is still poor
  prose — the code checks structure, not quality.
- **No real GitHub.** The `gh` path is covered by `tests/test_split.py::test_gh_mode_creates_labelled_issues`
  against the repo's stub, not against a live repository. Label names, `gh issue create` output
  parsing and `gh issue view` are not proven against GitHub's real responses here.
- **No priority in this run.** Priority ordering and the `PRIO` column are covered by
  `tests/test_queue.py::test_priority_labels_order_the_queue` and
  `test_without_priority_labels_the_queue_stays_fifo`; this proof uses the default (unlabelled)
  order.
- **No recursive split.** A part is not split again; the plan is one level. Dependencies must name
  parts in the same plan.
- **No scheduling beyond labels.** There is no cost, load or capability discovery; a human sets the
  labels and the worker declares its capabilities.
