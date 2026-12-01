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
python3 fetch.py  $W --entities yolo2e,navy                  # snapshot + settle events
python3 ingest.py $W --backend dry --until 2026-12-01T00:00:00Z          # prompts only, free
python3 ingest.py $W --backend claude-cli --model <model> --until ...    # the paid run
python3 render.py $W                                         # pages/<entity>.md
python3 gate.py   $W sample                                  # precision sample -> review.md
python3 gate.py   $W summary                                 # all four gate numbers
```

## How it simulates production

- **One step per settle event**, not per issue. A reopened issue is ingested again each time
  it settles, because production would do the same.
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

- **Issues that never settle are never ingested.** Knowledge in comments on a long-open
  issue (TAM-139, for example) is invisible to ingest-on-close. Production needs a second
  trigger, such as new comments, or a periodic pass over open issues.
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
TAM-854. The params leak (TAM-855) and the unbounded prompt (TAM-856) are fixed. The
missing open-issue trigger (TAM-857) and weak supersession (TAM-858) are known limits.
