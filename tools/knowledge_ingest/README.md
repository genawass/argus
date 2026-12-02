# Knowledge ingest (v0, TAM-852)

Turns settled issues into **findings**: short claims about an entity (a model, a dataset, a
tool) that the next engineer working on it should know, each with a verbatim quote from the
issue it came from. Findings are rendered into one page per entity. This is the first build
step of TAM-845. It writes files only, with no schema or core change, and its job is to decide
whether model-driven ingest is good enough to build storage and delivery on.

Stdlib only. One model call per step, through headless Claude Code.

```sh
source /mnt/datasets/tam/env.sh                              # TAM_API_URL, TAM_API_TOKEN
W=~/ki-work                                                  # keep the workdir out of the repo
python3 fetch.py  $W --entities model/yolo2e,data/navy      # snapshot + ingest steps
python3 fetch.py  $W --reorder --quiet-hours 24             # rebuild steps, same snapshot
python3 ingest.py $W --backend dry --until 2026-12-01T00:00:00Z          # prompts only, free
python3 ingest.py $W --backend claude-cli --model <model> --until ...    # the paid run
python3 render.py $W                                         # pages/<entity>.md
python3 gate.py   $W sample                                  # precision sample -> review.md
python3 gate.py   $W summary                                 # all four gate numbers
python3 publish.py $W --dry-run                              # what would reach the board
python3 publish.py $W                                        # findings -> TAM (TAM-866)
```

## Publishing to the board (TAM-866)

`publish.py` sends a run's `findings.json` to TAM over the API, keeping statuses and the
`supersedes` / `disputed` links. Once it's there, issue reads, `tam export` and the
knowledge lint can see the findings. Re-running it is safe:

- `published.json` in the workdir maps each ingest id to its TAM id and records the links
  already sent. A re-run sends only new findings and new links. Links that reach a finding
  published earlier go through `POST /api/findings/{id}/links`.
- With no `published.json`, it refuses to publish if the board already holds findings from
  any of the run's issues (`--force` overrides).
- Afterwards it reads every finding back and reports any status that differs from the run.

Contradiction-pass links from a replay (`contradict.py --replay`) are applied with
`--links`, and links judged wrong by hand are left out with `--drop NEW:OLD`. On
2026-12-02 the pilot was published this way, from the v2 run with both replays' links minus
the two wrong ones from TAM-858:

```sh
V=~/knowledge-ingest-work/2026-12-01-sonnet55-v2-quiet24
python3 publish.py $V --links $V/links_a.json $V/links_b.json --drop F106:F9 F105:F9
```

## Production (TAM-868)

`run.py` is the nightly job (`tam-ingest.timer`, 07:15, before the 07:55 digest). Each run
lists the entity labels on the board (`model/`, `data/`, `hw/`, `tool/`, `sys/`), snapshots
every issue carrying one, ingests the settle and quiet steps that are due and not yet in
`processed.json` with the contradiction pass, publishes, and writes `last_run.json`. The
digest's "Knowledge ingest" section reports it, and the summary line says if a run failed
or none ran for 36 hours.

- **Workdir:** `$TAM_HOME/data/ingest`, on local disk and never in git. It was seeded once
  from the published pilot with `run.py --seed-from DIR --links ... --drop ...`.
- **Cost ceiling:** `--max-run-usd` (default 5). The check runs before each step, so a run
  can go one step over. Steps it doesn't reach wait for the next run.
- **Failures:** a failed model call stops ingest. Steps finished before it are still
  published, and the failed step is retried next run.
- **Model and binary:** `claude-sonnet-5-5`, the model the pilot was gated on. The binary
  is `TAM_KI_CLAUDE_BIN`, or else the newest Claude Code VS Code extension binary, found
  again on every run because its path changes with each extension update.
- **One run at a time:** a lock file makes a second run (for example a backfill started
  by hand) exit instead of overlapping.
- **Reviews flow back:** every run publishes, even with no steps due. A finding that a
  person superseded or rejected on the board after it was published is retired in
  `findings.json` too, so later steps stop seeing it as current (`publish.py --adopt-board`
  does the same by hand). Any other difference is still reported as a mismatch. Findings a
  person adds on the board directly, on an issue in the snapshot, are taken into
  `findings.json` too (`checks.board_only`), mapped to their board id so they are never
  published back. Later steps then see a correction like F524 instead of re-raising what it
  corrected.
- **Restatements:** an issue ingested twice (a quiet point, then its settle) is shown its own
  earlier findings, yet the model often re-records one with a detail more. A new finding
  whose distinctive tokens overlap an earlier current finding of the same issue at
  Jaccard >= 0.5 supersedes it (`checks.restates`). At 0.4-0.5 different claims about the
  same run start to match, so the bar stays at 0.5. The 55 such pairs already on the board
  were superseded once on 2026-12-02.

```sh
python3 run.py --dry-run               # what is due, no model calls
python3 run.py --max-run-usd 70        # a supervised backfill
deploy/install-timer.sh                # installs tam-ingest.timer with the others
```

## How it simulates production

- **One step per trigger event**, not per issue. Two triggers make a step:
  - **settle:** the issue reached review, done or cancelled, every time it did. A reopened
    issue is ingested again when it settles again, as production would do.
  - **quiet** (TAM-857): an issue's comments went quiet for `--quiet-hours` (default 24;
    0 = settle-only). Scanner comments don't count as activity, and a quiet point inside a
    settle's window is skipped. Since 2026-12-02 this also fires for an issue in review or
    closed: comments added while an experiment waits for review held corrections that were
    never read (54 comments on 39 issues). The prompt then says the issue is settled and asks
    only for what the later comments add. Rebuilding the order carries `processed.json` over
    to the new step numbers, matching steps by issue, time and kind. Without it, knowledge in issues
    that never close is invisible: TAM-139, frozen in backlog, held a trap re-hit by
    TAM-196. On the pilot, 24h adds 23 steps to the 86 settle steps and makes all 7
    rediscovery cases reachable in time.
- **Each step sees the issue as it was at that moment**: comments, status moves and metric
  points up to the settle time. A param is shown only if it was last set at or before the
  settle. Its value is then exactly what it was, reconstructed from the `set_params` audit
  events (TAM-855). Targets are shown as definitions only.
- **Each call sees the relevant findings accumulated so far**, so `supersedes` is detected
  the way it would be in production. Nothing is re-read. The context is capped
  (`--context-limit`, default 40; 0 shows all). Findings from related issues (parent,
  siblings, subtasks, links, the issue's own earlier settles) come first, and the rest are
  filled by distinctive-token overlap with the issue (TAM-856). Unbounded, v0 showed up to
  195 findings per step. At 30 or 40, every superseded finding v0 found was still visible
  where it was superseded (`gate.py context`).

## Contradiction pass (TAM-858)

The extraction call can mark `supersedes` itself, but that proved unstable: on the same
snapshot, cross-issue links went 14 → 6 between runs, even with the superseded finding
visible in context. `contradict.py` asks a separate, focused question after each step:
given the findings just recorded and up to 30 current findings of **other** issues (related
issues first, then by distinctive-token overlap), which pairs replace or contradict each
other?

- `new_supersedes_old` / `old_supersedes_new`: the second handles work recorded out of order,
  an issue closing after the issue that corrected it.
- `disputed`: real tension. Both stay current, marked `disputed_with`, and the page flags
  them, so readers see the conflict instead of two silently contradictory claims.

Run it inline with `ingest.py --contradiction-pass`, or over a finished run with
`contradict.py WORKDIR --replay --out links.json`. Score it with
`gate.py WORKDIR supersession --links links.json ...` against the 15 cross-issue entries on
the hand-built pages (`supersessions.json`).

Measured over the v2 run, twice: extraction alone hit 4/15. **The pass hit 7/15 in both
runs**, counting two correct disputes the scorer's issue sets miss. The two runs agreed on 19
links, all with the same relation. 25 of the 27 distinct links were judged correct by hand.
The 2 wrong ones superseded measurements over a framing point. The pass costs ~$2 per
80 steps.

## What a model may claim

Each proposed finding is checked mechanically before a later step can see it:

| check | rule | on failure |
|---|---|---|
| quote | appears verbatim in the issue as of the step (whitespace/case-insensitive) | `rejected` |
| entity | the issue carries it (directly or via its parent) | dropped; `rejected` if none left |
| numbers | every number in the claim appears in the issue as of the step, or its metrics/params (catches arithmetic) | flagged |
| supersedes | ids exist, are current, and share an entity | ignored |

Rejected findings are kept for the gate to count, but are never shown to later steps or
rendered.

## Known limits

- **An issue with no comments and no settle is never ingested.** On the pilot that is 1
  issue of 52.
- **Headless Claude Code cannot run with `--bare`** unless an API key is set, so each call
  still reads the user-level `CLAUDE.md`. Calls run with no tools, no MCP and no skills, in
  an empty directory, so that text can't make the model do anything; it only costs tokens.
- **The binary path** (`CLAUDE_CODE_EXECPATH`, or `TAM_KI_CLAUDE_BIN`) points into an IDE
  extension folder. A production timer needs a stable install or an API key.
- **`pitfall` is a fourth finding kind**, beyond the three TAM-845 approved. It was added
  so the recall gate could count operational traps, and is **kept** (user decision,
  2026-12-01): it accounted for 96 of 223 v0 findings and 2 of 6 recall hits.

## Status

v0 passed its gate (TAM-852): 90% strict precision with 0 wrong findings, 6/7 rediscovery
recall, and $7.01 for 83 steps on Sonnet 5.5. The production work is tracked under
TAM-854. The params leak (TAM-855), the unbounded prompt (TAM-856), the missing
open-issue trigger (TAM-857) and unstable supersession (TAM-858, the contradiction pass)
are addressed.
