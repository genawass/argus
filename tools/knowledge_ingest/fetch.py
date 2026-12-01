#!/usr/bin/env python3
"""Snapshot the issues for a set of entity labels, ready for ingest.

    python3 fetch.py WORKDIR --entities yolo2e,navy

Writes, under WORKDIR:
    issues/<KEY>.json   issue, comments, history, links, metrics, params, targets
    order.json          every settle event (an issue reaching review/done/cancelled),
                        in time order: one ingest step each

An issue belongs to an entity when it, or its parent, carries the entity label: the
pilot pages were built the same way. Each time an issue settles is a separate ingest
step, and ingest shows only what existed at that moment (see settle_events). Issues that
never settle are never ingested -- a limit of ingest-on-close the gate reports.
Read-only: GET requests only.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import SETTLED, get, require_env, write_json  # noqa: E402

ALL = "backlog,todo,in_progress,blocked,review,done,cancelled"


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


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--entities", required=True, help="comma-separated entity labels")
    args = ap.parse_args()
    require_env()
    entities = [e.strip() for e in args.entities.split(",") if e.strip()]
    out = Path(args.workdir)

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

    order = []
    for key, ents in sorted(members.items(), key=lambda kv: int(kv[0].split("-")[1])):
        detail = get(f"/api/issues/{key}", {"comments": 1, "history": 1})
        detail["metrics_all"] = get(f"/api/issues/{key}/metrics", {"limit": 2000})
        detail["metrics_latest"] = get(f"/api/issues/{key}/metrics", {"latest": 1})
        detail["params"] = get(f"/api/issues/{key}/params")
        detail["targets"] = get("/api/targets", {"issue": key})
        detail["entities"] = ents
        write_json(out / "issues" / f"{key}.json", detail)
        times = settle_events(detail.get("history") or [])
        for n, at in enumerate(times, 1):
            order.append({"key": key, "settled_at": at, "entities": ents,
                          "settle_n": n, "settles": len(times)})
    order.sort(key=lambda r: (r["settled_at"], int(r["key"].split("-")[1])))
    write_json(out / "order.json", order)
    keys = {r["key"] for r in order}
    print(f"{len(members)} issues for {entities}: {len(keys)} settled at least once, "
          f"{len(order)} settle events (ingest steps), "
          f"{len(members) - len(keys)} never settled -> {out}")


if __name__ == "__main__":
    main()
