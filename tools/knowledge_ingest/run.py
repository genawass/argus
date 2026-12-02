#!/usr/bin/env python3
"""Production knowledge ingest: one pass over every entity label, then publish (TAM-868).

    python3 run.py                       # the nightly job (tam-ingest.timer)
    python3 run.py --max-run-usd 70      # a supervised backfill
    python3 run.py --dry-run             # snapshot and count what is due; no model calls
    python3 run.py --seed-from PILOT_DIR [--links ... --drop ...]   # once, from a published pilot

Each run:
  1. lists the entity labels on the board (model/, data/, hw/, tool/, sys/);
  2. snapshots every issue carrying one, itself or through its parent (fetch.py), and
     rebuilds the step order: settles and quiet periods (TAM-857);
  3. ingests the steps that are due and not yet processed, oldest first, with the
     contradiction pass, stopping before the next step once --max-run-usd is spent
     (ingest.py; processed.json is the high-water mark, so each trigger runs once);
  4. publishes new findings and links to the board (publish.py);
  5. writes last_run.json, which the daily digest reports.

The workdir is $TAM_HOME/data/ingest: local disk, never in git. A failed step stops
ingest; what finished before it is still published, and the step is retried next run.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import publish  # noqa: E402
from common import get, read_json, require_env, write_json  # noqa: E402

PREFIXES = ("model/", "data/", "hw/", "tool/", "sys/")
VOCAB = HERE.parent / "vocabulary" / "entity_labels.local.json"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_workdir():
    home = Path(os.environ.get("TAM_HOME") or Path.home() / ".local" / "share" / "tam")
    return home / "data" / "ingest"


def claude_bin():
    """TAM_KI_CLAUDE_BIN if set, else the newest Claude Code VS Code extension binary.

    The extension folder is versioned (anthropic.claude-code-2.1.334-linux-x64), so its
    path changes on every update; resolving it per run keeps the timer working."""
    if os.environ.get("TAM_KI_CLAUDE_BIN"):
        return os.environ["TAM_KI_CLAUDE_BIN"]
    found = []
    for p in Path.home().glob(".vscode*/extensions/anthropic.claude-code-*/resources/native-binary/claude"):
        m = re.search(r"claude-code-(\d+(?:\.\d+)*)", str(p))
        if m and os.access(p, os.X_OK):
            found.append((tuple(int(x) for x in m.group(1).split(".")), str(p)))
    if found:
        return max(found)[1]
    return shutil.which("claude") or sys.exit("no claude binary: set TAM_KI_CLAUDE_BIN")


def entity_labels():
    return sorted(l["name"] for l in get("/api/labels") if l["name"].startswith(PREFIXES))


def due_steps(W, until):
    order = read_json(W / "order.json", [])
    done = set(read_json(W / "processed.json", []))
    due = [r for r in order if r["settled_at"] < until]
    return due, [r for r in due if f"{r['key']}#{r['n']}" not in done]


def calls_since(W, offset):
    path = W / "calls.jsonl"
    if not path.exists():
        return []
    with open(path) as fh:
        fh.seek(offset)
        return [json.loads(line) for line in fh if line.strip()]


def seed(W, pilot, vocab=VOCAB, links=(), drop=()):
    """Start the production workdir from a pilot run already published to the board.

    Copies findings.json and published.json, marks the pilot's finished steps processed,
    and renames finding entities to the board's current labels (the pilot predates the
    2026-12-02 rename), so later steps see the pilot findings in context."""
    pilot = Path(pilot)
    if (W / "findings.json").exists():
        sys.exit(f"{W} already has findings.json; refusing to overwrite it")
    if not (pilot / "published.json").exists():
        sys.exit(f"{pilot} has no published.json: publish the pilot first (publish.py)")
    rename = {}
    if vocab.exists():
        data = json.loads(vocab.read_text())
        rename = {old: p + old for p, olds in data.items() if not p.startswith("_") for old in olds}
    findings = read_json(pilot / "findings.json")
    if links:                     # the replay links the pilot was published with (publish.py --links)
        findings, n = publish.prepare(findings, publish.load_links(links, drop, read_json(pilot / "order.json")))
        print(f"applied {n} pilot links")
    for f in findings:
        f["entities"] = [rename.get(e, e) for e in f["entities"]]
    steps = sorted({c["step"] for c in calls_since(pilot, 0) if "step" in c and "error" not in c})
    W.mkdir(parents=True, exist_ok=True)
    write_json(W / "findings.json", findings)
    write_json(W / "processed.json", steps)
    shutil.copy(pilot / "published.json", W / "published.json")
    print(f"seeded {W}: {len(findings)} findings, {len(steps)} processed steps, "
          f"{sum(1 for f in findings for e in f['entities'] if '/' in e)} prefixed entity tags")


def run(W, args, log=print):
    report = {"started_at": now_iso(), "workdir": str(W), "dry_run": args.dry_run,
              "max_run_usd": args.max_run_usd, "error": None}
    try:
        entities = entity_labels()
        report["entities"] = len(entities)
        subprocess.run([sys.executable, str(HERE / "fetch.py"), str(W), "--entities", ",".join(entities),
                        "--quiet-hours", str(args.quiet_hours)], check=True, capture_output=True, text=True)
        until = now_iso()
        due, pending = due_steps(W, until)
        report.update(steps_due=len(due), steps_pending_before=len(pending))
        log(f"{len(entities)} entity labels; {len(due)} steps due, {len(pending)} not yet ingested")
        if args.dry_run:
            report.update(steps_done=0, steps_pending=len(pending), cost_usd=0.0)
            return report
        if pending:
            _ingest(W, args, until, report)
        else:
            report.update(steps_done=0, steps_pending=0, cost_usd=0.0)
        # Publish even with nothing new: it also brings back reviews made on the board.
        findings = read_json(W / "findings.json", [])
        if findings:
            res = publish.publish(W, findings, publish.Api(), f"{args.model} knowledge_ingest prod",
                                  log=log, adopt=True)
            if res["adopted"]:
                write_json(W / "findings.json", findings)
            report["published"] = {"findings": res["import"], "links": res["links"],
                                   "mismatches": len(res["mismatches"]),
                                   "adopted": len(res["adopted"])}
    except Exception as err:          # reported in the digest, not swallowed
        report["error"] = f"{type(err).__name__}: {err}"[:500]
    finally:
        report["finished_at"] = now_iso()
    return report


def _ingest(W, args, until, report):
    """Run ingest.py over the pending steps and record what it did in `report`."""
    offset = (W / "calls.jsonl").stat().st_size if (W / "calls.jsonl").exists() else 0
    before = {f["id"] for f in read_json(W / "findings.json", [])}
    cmd = [sys.executable, str(HERE / "ingest.py"), str(W), "--backend", "claude-cli",
           "--model", args.model, "--contradiction-pass", "--until", until,
           "--max-run-usd", str(args.max_run_usd), "--claude-bin", claude_bin()]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    (W / "logs").mkdir(exist_ok=True)
    with (W / "logs" / f"{report['started_at'][:10]}.log").open("a") as fh:
        fh.write(proc.stdout + proc.stderr)
    calls = calls_since(W, offset)
    ok = [c for c in calls if "error" not in c]
    report["cost_usd"] = round(sum((c.get("cost_usd") or 0) + (c.get("pass_cost_usd") or 0)
                                   for c in ok), 4)
    report["steps_done"] = len(ok)
    report["stopped_at_ceiling"] = "stopped at the run ceiling" in proc.stdout
    failed = [c for c in calls if "error" in c]
    if proc.returncode != 0:
        report["error"] = (failed[-1]["step"] + ": " + failed[-1]["error"][:300]) if failed \
            else (proc.stderr.strip().splitlines() or ["ingest failed"])[-1][:300]
    new = [f for f in read_json(W / "findings.json", []) if f["id"] not in before]
    report["findings_new"] = {s: sum(f["status"] == s for f in new)
                              for s in ("current", "superseded", "rejected")}
    report["steps_pending"] = len(due_steps(W, until)[1])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workdir", default=None, help="default: $TAM_HOME/data/ingest")
    ap.add_argument("--max-run-usd", type=float, default=5.0)
    ap.add_argument("--model", default="claude-sonnet-5-5", help="the model the pilot was gated on")
    ap.add_argument("--quiet-hours", type=float, default=24.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--seed-from", default=None, metavar="PILOT_DIR")
    ap.add_argument("--links", nargs="*", default=[], help="with --seed-from: as given to publish.py")
    ap.add_argument("--drop", nargs="*", default=[], help="with --seed-from: as given to publish.py")
    args = ap.parse_args()
    W = Path(args.workdir) if args.workdir else default_workdir()
    if args.seed_from:
        seed(W, args.seed_from, links=args.links, drop=args.drop)
        return
    require_env()
    W.mkdir(parents=True, exist_ok=True)
    with open(W / ".lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("another ingest run holds the lock")
        t0 = time.time()
        report = run(W, args)
        report["wall_s"] = round(time.time() - t0)
    if not args.dry_run:
        write_json(W / "last_run.json", report)
        write_json(W / "runs" / f"{report['started_at'].replace(':', '')}.json", report)
    print(json.dumps(report, indent=1))
    sys.exit(1 if report.get("error") else 0)


if __name__ == "__main__":
    main()
