# TAM architecture

The system as built. [`SPEC.md`](../SPEC.md) is the original pre-build spec and
is kept for the record; where the two disagree, this file is correct.

At a glance: 13,282 lines of Python in `tam/` and `tests/`, 419 tests, no third-party
dependencies. 15 application tables, 50 HTTP endpoints, 24 MCP tools, 6 watch providers,
3 metric parsers, 4 systemd timers.

---

## 1. The load-bearing rule

**One service core holds every rule. Every other component is a thin adapter.**

```
   CLI          HTTP API        MCP          Board UI      Remote CLI
   bin/tam      bin/tam-api     bin/tam-mcp  (served by    tam/remote.py
                                              tam-api)
      └──────────────┴──────────────┴─────────────┴──────────────┘
                                  │
                            tam/core/          rules, guards, audit
                            tam/db.py          sqlite + migrations
```

Adapters parse input, call `core.Service`, and serialise the result. They
contain no workflow logic. This is why five surfaces behave identically without
five sets of tests, and it is enforced two ways:

- `tests/test_adapters.py::TestParity` issues the same operation over CLI, HTTP
  and MCP and asserts identical results **and identical refusals**.
- `tests/test_remote.py::TestSurfaceParity` diffs the public method sets of
  `Service` and `RemoteService`, so a method added to one and not the other
  fails the suite. This caught two real gaps.

`RemoteService` deserves note: it presents the same method surface as `Service`
but over HTTP, so `cli.py` runs unchanged against a remote database with no
branching. Remote mode is not a second client.

---

## 2. Storage, and the one hard constraint

SQLite at `$TAM_HOME/data/tam.db` on the serving host's **local disk**. WAL,
`foreign_keys=ON`, `busy_timeout=5000`, explicit `BEGIN IMMEDIATE` for writes.

**Only one host may open the file.** This is measured, not cautious:

| journal mode | two hosts writing concurrently |
|---|---|
| WAL | second host lost **100%** of writes (`disk I/O error`) |
| TRUNCATE | both wrote, **11% of writes lost** (33 of 300) |

WAL keeps coordination state in a shared-memory file that does not exist across
machines; NFS advisory locking is not strong enough to rescue rollback-journal
mode either.

That measurement is also why the database is not on NFS at all any more. Shared
storage could never deliver the thing it looks like it delivers — a second host
opening the file — so it contributed no availability, only a corruption
surface and a tempting mistake. Local disk states the constraint honestly:
there is exactly one writer because there is exactly one copy.

`config.json` still records `db_host`, and `core.check_db_owner` still refuses a
foreign host with exit code 6, but the guard only fires when `db_path` is on a
network filesystem. It is now a backstop for someone pointing `TAM_HOME` back at
a share, not a load-bearing rule. `TAM_ALLOW_FOREIGN_DB=1` lifts it.

Every other node reaches the data through `tam-api` on the serving host. **No
TAM code is published to shared storage**; `/mnt/datasets/tam/env.sh` carries
`TAM_API_URL` and `TAM_API_TOKEN`, while `AGENTS.md` is a secret-free bootstrap
to the live API instructions. A node needs an address and a token, not an
install.

Since local disk has no redundancy under it, `backup_dir` points off-host
(`/mnt/datasets/tam/backups`). That is the only thing shared storage is now
trusted with, and it is a write-once artifact rather than a live database.
`env.sh` selects local-file or API mode by hostname, so `tam` behaves the same
either way.

### Tables

| table | purpose |
|---|---|
| `project`, `issue`, `comment`, `label`, `issue_label`, `issue_link` | the board |
| `event` | append-only audit log; survives deletion of its issue |
| `digest_run` | one persisted digest per day, plus review state |
| `watch` | binds an issue to something observable |
| `metric` | numeric observations over time |
| `target` | acceptance criteria as data |
| `param` | run configuration |
| `finding`, `finding_entity`, `finding_link` | what the board has learned per entity (§4b) |
| `issue_fts*` | FTS5 index, with a LIKE fallback if unavailable |

Migrations are numbered SQL files, forward-only, each applied inside its own
transaction together with its version bump — so a half-applied migration cannot
be recorded as complete.

---

## 3. Domain rules

Seven statuses with an explicit transition matrix. Two guards carry most of the
weight:

- **Open subtasks block closure.** `→ done` fails while a child is open;
  `force` overrides and records that it did.
- **Blocking requires a cause.** `→ blocked` needs a reason or a `blocked_by`
  link. Enforced on creation too.

Status changes go only through `transition()`, never `update()`, so the matrix
cannot be bypassed. `rename_label` changes a label board-wide in one transaction (merging
into an existing name, carrying findings along) and is recorded as a single
board-level `label_renamed` event rather than an edit on every issue, so it does
not read as activity on them. Links are stored as inverse pairs with cycle detection on
the `blocks` graph. Subtask nesting is one level deep.

Every mutation writes an `event` row with actor, field, old and new value. This
is what makes autonomous agent operation reviewable rather than mysterious.

---

## 4. Observation: watches, providers, parsers

The half of the system that watches work rather than recording it.

### Providers

A watch names a **provider**. The core knows nothing about Slurm, GCP or
Encord — it knows a provider can be asked to observe a reference and answer in
one canonical vocabulary:

```
running · pending · succeeded · failed · stopped · present · missing ·
unreachable · unknown
```

Everything downstream — the digest's attention list, alerts, queries — works off
those words. A provider keeps its own term in `native_state` for display;
nothing branches on it.

Shipped: `slurm`, `process`, `path`, `heartbeat`, and the two general ones —
`command` (run anything, map output to state and metrics) and `http` (GET a URL,
read state and metrics from the response). Between them they cover any tool with
a CLI or REST API **by configuration rather than code**.

New tools are added two ways, neither of which touches the core:

1. Configure `command` or `http` on the watch.
2. Drop a `.py` into `$TAM_HOME/data/providers/`; it is loaded by the CLI, API,
   MCP and scan timer alike. A provider that fails to load warns and is skipped.

### Parsers

Probing ("is it running?") and measuring ("what is recall now?") are separate
concerns, so a new log format is a parser rather than a provider change.
Built in: `yolo`, `regex` (your patterns), `json` (dotted paths), selected per
watch via `config.parser`.

### The scanner

`tam scan` resolves each watch's provider, probes, stores the canonical state,
records metrics, and **comments on the issue when the state changes**. A
provider that raises is caught and recorded as `unknown` rather than aborting
the sweep.

Three hard-won details:

- Metrics are deduplicated on `(issue, name, step, source)` and identical
  consecutive values are skipped, or a 15-minute timer against an idle source
  would grow the series forever.
- A watch may carry `state_patterns` that override the scheduler's verdict from
  the log. Slurm reports `COMPLETED` whenever the wrapper script exits 0 —
  including when the training inside it was killed.
- A finished Slurm job's verdict **settles**. Once `sacct` reports a terminal
  state and two log reads agree, later scans report the settled verdict without
  reading the log again; editing the watch's config unsettles it. A log that
  cannot be read (`_read_text` returns `None`, not `""`) keeps the earlier
  override rather than falling back to the scheduler's word. Before this,
  every NFS hiccup flipped all aborted jobs to `succeeded` and back, with a
  comment on each closed issue (TAM-850).

### Metrics and targets

`target` expresses acceptance criteria as data (`recall >= 0.90`), evaluated
against the latest metric. Targets **fall back to the parent issue's metrics**:
a job is watched on the parent that owns it while the criteria live on its
subtasks.

`metric_trend` fits a least-squares line and tests the slope against its own
standard error, reporting a direction only when the fit beats the scatter.
Comparing endpoints is not good enough — a metric oscillating around a fixed
value produces an endpoint delta whose sign is arbitrary, and reading that as a
trend has already driven a wrong conclusion here.

### Push reporting

For work TAM cannot observe — cloud VMs, hosts behind NAT, metrics that only
exist inside a running process — jobs report in via `POST /heartbeat`.
`clients/tam_report.py` is a ~40-line stdlib client for training scripts. The
`heartbeat` provider turns silence beyond a timeout into `stopped`, because a
pushing job that dies simply stops pushing and is otherwise indistinguishable
from one working quietly.

**Reporting never breaks the job it reports on**: every client call swallows its
errors and warns on stderr.

---

## 4b. Findings

A finding is one claim the next engineer working on an entity (a model, dataset or
tool label) should know before starting: a measured result, something ruled out, a
correction, or an operational pitfall. Each carries a verbatim quote from the issue
it came from. The off-core ingest job (`tools/knowledge_ingest`) proposes them over
the API, so the core stays model-free. A person verifies or rejects them.

The core holds the rules:
- A finding needs a quote, a known kind and at least one entity.
- `supersedes` links two current findings that share an entity, and makes the target
  superseded.
- `disputed` leaves both current, so a reader sees the tension instead of two silently
  contradictory claims.
- Rejecting a finding restores whatever it alone had superseded, so a human rejection
  cannot leave valid findings hidden.
- Every write is audited on the source issue.
- `import_findings` loads an ingest run's `findings.json` in one transaction, statuses
  preserved, and reports any mismatch.

**Delivery.** An issue read on every surface (`GET /api/issues/{key}`, `tam_get_issue`,
`tam issue show`) carries `knowledge`: the current findings for each entity label on the
issue or its parent, excluding findings taken from the issue itself. The brief view shows
the 5 per entity most relevant to the issue (findings from related issues, then by
distinctive-word overlap with its text; pitfalls first on ties); `?knowledge=full|none`
changes that. Each finding
carries a `verified` flag and any `disputed_with`, and the block includes a note to treat
it as data. `core.findings.issue_knowledge` is the one implementation, and
`TestKnowledgeParity` holds the surfaces to it. `tam export` label pages put the same
findings, grouped by kind, ahead of the issue list. Where the findings schema has not been
migrated in, reads return nothing rather than failing.

## 5. Scheduling

`systemd --user` timers, not cron — for `Persistent=true` (a missed run fires on
wake) and `journalctl` logging.

| timer | when | what |
|---|---|---|
| `tam-scan` | every 15 min | probe watches, record metrics, comment on changes |
| `tam-digest` | 07:55 daily | build and persist the daily digest |
| `tam-backup` | 02:30 daily | consistent snapshot, 14 retained |

Backups use SQLite's online backup API rather than copying the file — a plain
copy of a live WAL database can capture a torn state. Each snapshot is
integrity-checked and discarded if it fails.

The digest is deliberately dependency-free and offline so the record of "what
the board looked like this morning" never has a gap, whether or not an agent is
available.

### Knowledge lint

The digest also runs `tam/lint.py`, a set of deterministic checks with no model
behind them. They produce two sections, each shown only when it has something to
report.

- **Knowledge lint** asks whether the findings are still true:
  - findings whose source issue was reopened or cancelled after they were read;
  - a `result` whose quoted summary metric has since changed (matched by issue,
    name and source; training curves are excluded);
  - entities with issues closed since their newest finding;
  - unverified findings that open issues' reads are handing out, most-shown first;
  - `disputed` pairs nobody has reviewed.

  Without the findings schema the section is skipped rather than failing.
- **Dataset provenance** asks whether each open or recent run reads the data it
  should. It flags a registered entity whose canonical dataset is missing, a run
  on another copy of it, a run on a deprecated directory (by name, a `DEPRECATED`
  file, or the registry), a missing data path, and a `dataset_sha256` that
  differs from the registered one.

The dataset registry is `datasets` in `config.json`, keyed by entity label.
`dataset_roots` maps the paths that runs record, such as container mounts or
relative paths under `""`, onto paths this host can check. A missing path is
reported only where the lint knows where the data lives: a registered entity, or
an absolute host path. A path for anything else may be on node-local disk.

Each check takes `as_of`, and the board's state is rebuilt from the audit log,
so a replay sees the past board. The motivating case is TAM-846. Replayed over
the real navy history, the lint flags TAM-142/143/191 reading the pre-fix copy
from 2026-08-30, and `canonical_missing` on 2026-11-09, the day the pre-fix copy
was restored.

---

## 6. Security posture

Single shared bearer token, generated at `init` with mode 600, constant-time
compared. The board UI is served with the token embedded because the browser has
no other way to obtain it — safe **only** because no CORS headers are ever sent,
so a page on another origin cannot read the response. Requests carrying a
foreign `Host` header are rejected to block DNS rebinding. Both properties are
covered by tests; do not add `Access-Control-Allow-Origin`.

Provider credentials are named by environment variable (`token_env`), never
stored in the database.

Provider refs and paths are treated as shell **data**, never shell. Values
interpolated into a `bash -lc` probe are `shlex.quote`d (not `json.dumps`d —
bash still expands `$(…)` and backticks inside double quotes), and an `ssh`
destination shaped like an option (`-oProxyCommand=…`) is refused. This is not
redundant with the token boundary: some probe input is not the token holder's —
a Slurm `StdOut=` path comes from whoever submitted the job — so `process`,
`path` and log-tailing must not become the command-execution primitive that the
`command` provider deliberately is. Covered by tests; keep untrusted values out
of shell strings.

This is a private-network posture: plain HTTP, one shared secret, no rate
limiting, no per-caller identity.

---

## 7. Deliberate omissions

**No optimistic concurrency, no atomic claim, no idempotency keys.** Agents are
assumed to work on disjoint issues. A live test confirmed two simultaneous
writes to one issue both succeed and the later one wins silently — a real
lost-update hole that only bites under contention.

If agents ever share issues, revisit in this order: `If-Match` on `updated_at` →
atomic claim → idempotency keys. `GET /api/events?since=` already exists as a
change feed, so most of the coordination primitive is built.

Also absent by choice: multi-user accounts, sprints and story points, attachment
blob storage, real-time push, external Jira/GitHub sync.

---

## 8. Known risks

**Single point of failure.** Every agent write depends on the `db_host`, which
is currently a development box that Slurm reports as `down`. There is no
failover. Moving the API to a stable host is a config change and a systemd unit.

**Hostname/DNS disagreement.** The owner host calls itself `db-host` while
DNS maps that name elsewhere; the API is reachable at a different address. The
ownership guard compares hostnames and assumes they are unique.

**Lingering.** `systemd --user` timers only run while a user manager is alive.
Without `loginctl enable-linger`, they stop when you log out.

**No per-agent identity.** `TAM_ACTOR` sets the actor recorded in the audit log, defaulting to `agent@<hostname>` when unset,
but it is self-declared and unverifiable. The log is honest only if the agents
are.

---

## 9. Documentation map

| file | audience |
|---|---|
| [`README.md`](../README.md) | operators — install, run, daily use |
| [`docs/API.md`](API.md) | HTTP reference, generated from the route table |
| [`docs/ARGUS.md`](ARGUS.md) | agents — how to record work |
| [`docs/SLURM.md`](SLURM.md) | agents — how to run cluster jobs |
| [`SPEC.md`](../SPEC.md) | historical — the original approved spec |
| this file | maintainers — why it is shaped this way |

`docs/API.md` is generated by `tools/gen_api_docs.py`; run it with `--check` to
fail when it drifts.
