# Board conventions

How the board is meant to be filled in. These are conventions, not constraints:
`core` enforces the workflow matrix, not this file. But a board that ignores
them stops answering the one question it exists to answer — *what should I work
on next?*

---

## 1. The problem this fixes

An audit on 2026-08-13 found **34 of 39 issues typed `task`**, with `spike` used
three times. One type was carrying four different kinds of thing, and because
`in_progress` meant something different for each, the WIP number was measuring
nothing:

| what it really was | examples at the time | when is it done? |
|---|---|---|
| container | TAM-1 (8 children), TAM-2 (15), TAM-3 (3), TAM-4 (8) | never — it rolls up |
| standing goal | TAM-5 "Accuracy above 90", TAM-6 "Error rate below 10" | when a metric crosses |
| planning | TAM-11 "Architecture spec" | when a decision is written |
| real work | TAM-20 retrain, TAM-37 materialize | when an artifact exists |

Eighteen issues were `in_progress` against a `wip_limit` of 3. Six of them —
four containers and two standing goals — were not work anyone could do.

---

## 2. Sort by done-condition, not by subject

**The question that assigns the type is "what has to be true for this to
close?"** Subject matter is irrelevant; two issues about the same model can be
different types.

### `task` — done when an artifact exists

A file, a trained model, a deployed binary, a materialized directory. The
done-condition is checkable by looking at something that did not exist before.

> TAM-41 *Regenerate the label set for the training corpus* — done when the
> labels are on disk.

### `spike` — done when a decision is written

Investigation, evaluation, spec work. The output is knowledge, so it is only
done when the knowledge is **recorded on the issue as a comment**. A spike that
ends in someone's head is not done.

> TAM-23 *Evaluate two candidate training frameworks* — done when the board says
> which one and why.

Because the output is a decision, a spike is where an unknown gets *closed*.
If a spike's answer creates work, that work is a new `task`; do not let the
spike mutate into the implementation.

### `bug` — done when behaviour changes

Something already built does the wrong thing. A diagnosis with no fix is a
`spike`; the `bug` closes when the behaviour is corrected.

### `chore` — done when a recurring obligation is discharged

Backups, upgrades, cleanups. No lasting artifact, no decision.

---

## 3. Goals are targets, not issues

**An outcome expressed as a threshold is a `target`, not an issue.** TAM has
first-class machinery for this — `POST /api/issues/{key}/targets` with a metric,
an operator and a value — and the digest already reports unmet ones under
`targets_unmet`.

The test: *can effort alone close it?* "Train model X" closes when someone
finishes. "Accuracy above 90" closes when a number moves, which may never happen.
The second is an acceptance criterion and belongs on the work it judges.

TAM-5 and TAM-6 were the worked example. Both were issues whose entire content
was a threshold; both read their metric from TAM-1 (`metric_from: TAM-1`) even
before the change, because TAM-1 is where the metric was recorded. They are now
targets on TAM-1 — same metric, same threshold, same note — and TAM-1 reports
`recall >= 0.9` and `precision >= 0.9` directly.

Note the distinction that matters: **work that carries a target stays a task.**
TAM-14 (*Train on the full corpus*, `map50 >= 0.75`) and TAM-32 (*Add an
augmentation stage*, `accuracy >= 0.9`) are real work being *judged* by a
target. Only an issue that is *nothing but* a threshold should be collapsed.

---

## 4. Containers are not work

Nesting is a single level (`core/issues.py::_resolve_parent`), so any issue
named as a parent is a container and any issue with a parent is a leaf.

A container's status is a reflection of its children. It goes `in_progress`
because work started underneath it, and nobody ever sits down to work on it
directly. As of 2026-08-13 the digest reflects this: `wip` counts leaf issues
only, so containers no longer consume the limit. Covered by
`tests/test_digest.py`.

This is also why a container with only closed children still does not count —
it is a grouping, and closing the children does not turn it back into work.

**Keep containers thin.** A container's body should say what the group is for;
put the work in the leaves. If you find yourself commenting progress on a
container, the work probably wants a leaf of its own.

---

## 5. Worked example

A model-delivery project, decomposed by done-condition rather than by subject —
note that every row below is about the same model, and no two rows are the same
type:

| issue | type | done when |
|---|---|---|
| Deliver the model (TAM-18) | container | rolls up |
| Settle the label taxonomy | `spike` | the competing schemes are reconciled in writing |
| Regenerate the label set (TAM-41) | `task` | the labels are on disk |
| Handle oversized inputs in the labeller | `task` | large frames are processed without downscaling |
| Make the labeller robust on the second sensor | `task` + target | a task to build it, a target to judge it |

The last row is the point of the whole scheme. "Make it robust" as a bare task
has no done-condition and would sit `in_progress` for months — exactly the
failure TAM-5 and TAM-6 demonstrated. Split into a task that builds something
and a target that says what "robust" means as a number, and both halves become
answerable.

---

## 6. Waiting, reopening, and negative results

Three recurring ways the board misreports effort. A 2026-11-05 analysis of 400
issues found that a large share of apparent rework was bookkeeping, not
difficulty (`tools/session_analysis` reproduces it).

- **Waiting on a human is `review` or `blocked`, never `todo`.** `todo` means
  "decided, not started, anyone may take it". An agent that parks its issue
  there while it waits for a decision makes finished-or-stalled work look like
  rework, and puts a claimed issue back in the pull queue.
- **Every move backward carries a reason.** It is not enforced; a move without
  one is stamped `[no reason given]` and listed in the digest. Make it a hard
  rule only once agents have had time to adapt.
- **A sound run that failed is a result, not rework.** Close it normally and
  label it `result/negative`. The digest marks it and the analysis tooling counts
  it separately.

Parents are not touched by any of this: a rollup comments, it does not move
status (see `ARGUS.md`).

### No mandatory spec template

Considered and rejected. Across 289 issues, body length, headings, acceptance
wording, non-goals and references to prior work did not separate tasks that
converged from tasks that struggled; the struggling ones had *longer*, more
detailed bodies, probably because hard tasks attract long specs. The one weak
hint (not significant after allowing for the number of things tested) was that
issues bundling several deliverables struggled more, which is the existing
advice: split them. Do not add a template on this evidence.

### Steering signal

`tools/session_analysis/publish_prompt_counts.py` records how many human prompts
each issue took, from session transcripts, as the `human_prompts` metric. The
digest lists open leaf issues at five or more under "Most steered open issues".
Read it as "worth a look": a session steering several issues counts for each.

### Label the entities an issue touches

Findings (`tam/core/findings.py`) are filed under **entity labels**: a prefixed
label naming a thing that knowledge accumulates about. Ingest, the knowledge
lint and the `knowledge` block on every issue read all key on these labels.
An issue without one teaches the board nothing reusable.

| prefix | for | examples |
|---|---|---|
| `model/` | architectures and model families | `model/yolo2e`, `model/rfdetr` |
| `data/` | datasets, domains, sensors, imaging conditions | `data/navy`, `data/thermal` |
| `hw/` | hardware targets | `hw/orin`, `hw/dla` |
| `tool/` | codebases and simulators | see `GET /api/labels` |
| `sys/` | programme codenames | see `GET /api/labels` |

- Tag every issue with each entity it touches, not only the main one. A run of
  YOLO2E on navy data gets both `model/yolo2e` and `data/navy`. A subtask
  inherits its parent's labels for this purpose, so tag the parent.
- Workflow labels (`story`, `experiment`, `epic-1`, `ws/...`, `result/negative`)
  stay as they are. They describe the work, not the thing.
- A new entity gets a prefixed label from the start. Fix a vocabulary mistake
  with `tam label rename OLD NEW`, which renames the label on every issue and
  every finding at once, never by relabelling issues one by one. The current
  mapping lives in `tools/vocabulary/entity_labels.local.json`, kept out of
  git because the repo is public; `entity_labels.json` is the same shape with
  placeholders for the codenames.

---

## 7. Quick reference

- Artifact → `task`. Decision → `spike`. Behaviour change → `bug`. Obligation → `chore`.
- A threshold on its own → a **target**, on the issue it judges.
- Has children → container. Don't work it, don't count it.
- A `spike` is done when its answer is **written on the issue**.
- If you cannot say what closes an issue, it is not ready to be `in_progress`.
- Waiting on a human → `review` or `blocked`. Moving backward → give a reason.
- Sound run, hypothesis failed → close it, label `result/negative`.
- Tag the entities it touches: `model/`, `data/`, `hw/`, `tool/`, `sys/`.
