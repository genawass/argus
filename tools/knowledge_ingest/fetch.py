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
    """Times an issue's comments went quiet: `hours` after a comment with no follow-up.

    Scanner comments are not activity (TAM-850: they flap). A quiet point is skipped when
    the issue settled inside the quiet window: the settle step already covers those
    comments. It is not skipped because the issue is settled at that moment: comments added
    while an issue waits in review (or after it closed) would otherwise never be read. On
    2026-12-02 that was 54 comments on 39 issues, among them corrections that had no finding.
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
        if any(t <= s <= fire for s in settles):
            continue
        out.append(fire)
    return out


def events_for(issue, hours):
    """All ingest steps for one issue, numbered in time order."""
    ev = [(at, "settle") for at in settle_events(issue.get("history") or [])]
    ev += [(at, "quiet") for at in quiet_events(issue, hours)] if hours > 0 else []
    ev.sort()
    history = issue.get("history") or []
    return [{"key": issue["key"], "settled_at": at, "kind": kind, "entities": issue["entities"],
             "n": n, "steps": len(ev),
             **({"status": status_at(history, at)} if kind == "quiet" else {})}
            for n, (at, kind) in enumerate(ev, 1)]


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


def renumber_processed(old_order, new_order, processed):
    """Carry processed step ids over to a new numbering.

    Steps are numbered per issue in time order (KEY#n), so a step that appears earlier than
    existing ones (a rule change, an edited history) shifts the numbers after it. A step is
    the same step if its issue and time match."""
    def ident(order):
        # Issue, time, kind and position among same-time steps: an issue moved to review and
        # done in the same second has two settle steps at one timestamp.
        seen, out = {}, {}
        for r in sorted(order, key=lambda r: (r["key"], r["n"])):
            base = (r["key"], r["settled_at"], r.get("kind"))
            seen[base] = seen.get(base, 0) + 1
            out[f"{r['key']}#{r['n']}"] = base + (seen[base],)
        return out
    when = ident(old_order)
    new_id = {v: k for k, v in ident(new_order).items()}
    out = set()
    for sid in processed:
        if sid in when:
            if when[sid] in new_id:
                out.add(new_id[when[sid]])
        else:
            out.add(sid)                                  # no record of it: keep as it was
    return sorted(out)


def write_order(out, issues, hours):
    order = [row for i in issues for row in events_for(i, hours)]
    order.sort(key=lambda r: (r["settled_at"], int(r["key"].split("-")[1])))
    old = read_json(out / "order.json", [])
    processed = read_json(out / "processed.json")
    if old and processed is not None:
        moved = renumber_processed(old, order, processed)
        if moved != sorted(processed):
            write_json(out / "processed.json", moved)
            print(f"renumbered processed steps: {len(set(processed) - set(moved))} ids changed")
    write_json(out / "order.json", order)
    kinds = {k: sum(r["kind"] == k for r in order) for k in ("settle", "quiet")}
    keys = {r["key"] for r in order}
    print(f"{len(issues)} issues: {len(order)} steps ({kinds['settle']} settle, "
          f"{kinds['quiet']} quiet at {hours}h) over {len(keys)} issues; "
          f"{len(issues) - len(keys)} never ingested -> {out}")


if __name__ == "__main__":
    main()
