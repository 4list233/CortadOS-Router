# Soft outcome labels, tool lists in the route log, manual training on the Pro (#41): design notes

Status 2026-12-02: design only, nothing built, no training run anywhere. All three parts touch a schema, the trainer's input
or a live machine, so none is small enough to build alongside a cleanup script. Related: `docs/S1-OUTCOME-LOOP.md`
("Not in v1"), `docs/PROVIDER-PLAN.md` S1-c and S1-f.

## Today

- Teacher labels are already soft in expectation: `label.py` draws k samples and `build_sft.py` writes one example per sample.
- Outcomes are hard: one trace-teacher labelling per outcome, then one example, repeated when S1 under-routed. Nothing
  records how sure the label is.
- The `routes` table has no tool column. In the 7 days before 2026-12-02 17:54 the Air's snapshot has 31,574 rows, 0 with
  `task_context` and 0 with `forest_correction`.
- `s1/train` (S1-f) does not exist; `overnight.py` refuses outside its night window.

## A. Soft outcome labels

1. **Store.** Add optional `label_samples` (k answer objects) to new `outcomes` rows, keep `labels` as the majority answer,
   and record teacher id, k and prompt version. `outcomes` is append-only: old rows stay and mean k = 1.
2. **Sampling.** k = 3 independent trace-teacher calls on the same trace. Cost is 3× today's trace-teacher calls, through the
   same `quota.admit`. Holdout stays k = 1 with its fixed teacher until the bar is re-cached.
3. **Training.** In `outcome_examples`, emit one example per valid sample. Today's weight is `reps × (UPWEIGHT_HIGH if
   under)`. To keep an outcome's total weight the same, use `repetitions = weight` per outcome, dealt round-robin over the
   samples; with weight < k a deterministic subset would be dropped, so scale every outcome and teacher row by k
   together or keep the weight fractional in a trainer that supports it. This choice changes the training mix and needs a
   measured run, which is why it is not built here.
4. **Never soften** the outcome band, under-routing verdicts, the holdout grade, or the promotion bar. The label of an
   `outward` question must not be averaged away: if any sample says outward, keep every sample and report the disagreement.
5. **Check.** Same data, k = 1 vs k = 3, graded on the same holdout: ECE lower, under-routing and outward recall not worse.

## B. Tool lists in the route log

1. **Content.** Sorted unique client tool names, at most 256 names and 8 KiB of JSON, plus `total` and `truncated`. Names
   only: no descriptions, schemas, arguments or results. Accept `^[A-Za-z0-9_-]{1,128}$`; others become a counted
   `other`. MCP server names can reveal a connector, so they stay local like `request` and are not served by the
   Tasks view.
2. **Where.** Nullable column `tools TEXT` in `EXTRA_COLUMNS` (NULL = not recorded), set in the same `log_route`
   transaction. `log_route` is `INSERT OR REPLACE`, and a moved conversation rewrites its row, so every call site in
   `routing.py` (five) must pass the list or it is lost.
3. **Size.** At 31,574 rows a week, 1 KiB of names each adds ~32 MB a week to a 570 MB database (average request text
   today: ~6,000 characters). Better: a `tool_sets(hash PRIMARY KEY, names)` table and a 16-byte hash in `routes`, because
   one client sends the same set for days. Measure distinct sets on a copy first.
4. **Training.** S1 and teacher must see the same input (S1-b): adding tools to the student's prompt but not the
   teacher's would recreate the mismatch S1-b describes. Log first; change the input in a separate, reviewed step.
5. **Tests.** Old database migrates; absent vs empty list differ; caps; a move keeps the list; a write failure does not
   fail the request; the Tasks, usage and office views do not publish it.

Conflicts: this edits `core.py` / `routing.py`, which #170 and the bug sweep are changing. Build after those merge.

## C. Manual training on the Pro

The contract is PROVIDER-PLAN S1-f. Order, smallest first: `s1/train status` (read-only) → `start --train-only` with a lock
in the Studio's data home → checkpointed `stop` → `--label-only`. Preconditions checked before any pull: AC power, local
models unloaded or the owner's explicit go-ahead, free disk and memory, no other run's lock, same base model and code commit as
the Studio. The Pro never promotes; the Studio grades what comes back.

Supervised one-time test (owner present; **not run**): 1. `status`. 2. `start --train-only` with a 20-step cap on a copy of
the data home. 3. `stop` at about step 10; a checkpoint exists. 4. Resume; the step count continues. 5. Copy back; hashes
match. 6. Grade on the Studio without promoting. 7. Confirm `current.json` is unchanged.

## Unfulfilled (all #41 boxes)

- [ ] Soft labels written and used by training: not built.
- [ ] Route log entries include the tool list: not built.
- [ ] Manual training on the Pro documented and tested once: the test steps are above; no command exists, not tested.
