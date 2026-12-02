#!/usr/bin/env python3
"""Snapshot the issues for a set of entity labels, ready for ingest.

    python3 fetch.py WORKDIR --entities model/yolo2e,data/navy
    python3 fetch.py WORKDIR --reorder [--quiet-hours 24]   # rebuild order.json, no fetch

Writes, under WORKDIR:
    issues/<KEY>.json   issue, comments, history, links, metrics, params, targets
    order.json          the ingest steps, in time order (see events_for)

An issue belongs to an entity when it, or its parent, carries the entity label: the
pilot pages were built the same way. Each step shows only what existed at that moment.
Two triggers make a step:
  settle   the issue reached review, done or cancelled (every time it did);
  quiet    an open issue's comments went quiet for --quiet-hours (TAM-857), so knowledge
           in issues that never close -- TAM-139, frozen in backlog -- is not lost.
--reorder rebuilds order.json from an existing snapshot, so a re-run uses the same
issues as the run it is compared against. Read-only: GET requests only.
"""

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SCANNER, SETTLED, get, read_json, require_env, write_json  # noqa: E402

ALL = "backlog,todo,in_progress,blocked,review,done,cancelled"


def _shift(ts, hours):
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ") + timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def settle_events(history):
    """Every time the issue reached a settled status.

    Production ingests on each settle, so a reopened issue is ingested again when it
    settles again. Replaying every settle, each with only the content that existed then,
    is the faithful simulation: using only the last settle would hide knowledge that was
    available earlier, and using the final content at the first settle would leak comments
    written afterwards.
    """
    return [e["at"] for e in history
            if e.get("kind") == "transitioned" and e.get("new") in SETTLED]


def status_at(history, at):
    """The issue's status at `at`, replayed from its creation and transitions."""
    status = None
    for e in sorted(history, key=lambda e: e.get("at") or ""):
        if (e.get("at") or "") > at:
            break
        if e.get("kind") in ("created", "transitioned"):
            status = e.get("new")
    return status


def quiet_events(issue, hours):
    """Times an open issue's comments went quiet: `hours` after a comment with no follow-up.

    Scanner comments are not activity (TAM-850: they flap). A quiet point is skipped when
    the issue settled inside the quiet window -- the settle step already covers those
    comments -- or when it is settled at that moment.
    """
    history = issue.get("history") or []
    times = sorted(c["created_at"] for c in issue.get("comments") or []
                   if c.get("author") != SCANNER and c.get("created_at"))
    settles = settle_events(history)
    out = []
    for i, t in enumerate(times):
        fire = _shift(t, hours)
        if i + 1 < len(times) and times[i + 1] <= fire:
            continue                                  # the burst continues
        if any(t < s <= fire for s in settles) or status_at(history, fire) in SETTLED:
            continue
        out.append(fire)
    return out


def events_for(issue, hours):
    """All ingest steps for one issue, numbered in time order."""
    ev = [(at, "settle") for at in settle_events(issue.get("history") or [])]
    ev += [(at, "quiet") for at in quiet_events(issue, hours)] if hours > 0 else []
    ev.sort()
    return [{"key": issue["key"], "settled_at": at, "kind": kind, "entities": issue["entities"],
             "n": n, "steps": len(ev)} for n, (at, kind) in enumerate(ev, 1)]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--entities", help="comma-separated entity labels (required unless --reorder)")
    ap.add_argument("--reorder", action="store_true", help="rebuild order.json from the snapshot")
    ap.add_argument("--quiet-hours", type=float, default=24.0,
                    help="quiet-period trigger for open issues; 0 disables (settle-only, v0)")
    args = ap.parse_args()
    out = Path(args.workdir)
    if args.reorder:
        write_order(out, [read_json(p) for p in (out / "issues").glob("*.json")], args.quiet_hours)
        return
    if not args.entities:
        ap.error("--entities is required unless --reorder")
    require_env()
    entities = [e.strip() for e in args.entities.split(",") if e.strip()]

    issues = get("/api/issues", {"status": ALL, "limit": 5000, "brief": "false"})
    by_key = {i["key"]: i for i in issues}
    members = {}
    for i in issues:
        labels = set(i.get("labels") or [])
        if i.get("parent") in by_key:
            labels |= set(by_key[i["parent"]].get("labels") or [])
        hit = [e for e in entities if e in labels]
        if hit:
            members[i["key"]] = hit

    snap = []
    for key, ents in sorted(members.items(), key=lambda kv: int(kv[0].split("-")[1])):
        detail = get(f"/api/issues/{key}", {"comments": 1, "history": 1})
        detail["metrics_all"] = get(f"/api/issues/{key}/metrics", {"limit": 2000})
        detail["metrics_latest"] = get(f"/api/issues/{key}/metrics", {"latest": 1})
        detail["params"] = get(f"/api/issues/{key}/params")
        detail["targets"] = get("/api/targets", {"issue": key})
        detail["entities"] = ents
        write_json(out / "issues" / f"{key}.json", detail)
        snap.append(detail)
    write_order(out, snap, args.quiet_hours)


def write_order(out, issues, hours):
    order = [row for i in issues for row in events_for(i, hours)]
    order.sort(key=lambda r: (r["settled_at"], int(r["key"].split("-")[1])))
    write_json(out / "order.json", order)
    kinds = {k: sum(r["kind"] == k for r in order) for k in ("settle", "quiet")}
    keys = {r["key"] for r in order}
    print(f"{len(issues)} issues: {len(order)} steps ({kinds['settle']} settle, "
          f"{kinds['quiet']} quiet at {hours}h) over {len(keys)} issues; "
          f"{len(issues) - len(keys)} never ingested -> {out}")


if __name__ == "__main__":
    main()
