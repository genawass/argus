#!/usr/bin/env python3
"""Contradiction pass: link new findings to the existing findings they overturn (TAM-858).

    python3 contradict.py WORKDIR --replay --out links_a.json --model M   # over a finished run

The extraction call (ingest.py) can mark `supersedes` itself, but in the gate re-runs that
proved unstable: the same evidence, with the superseded finding visible in context, gave 14
cross-issue links in one run and 6 in another. Asking one call to extract findings AND notice
what they overturn splits its attention. This pass asks a separate, focused question after
each step: given the findings just recorded and the current findings of OTHER issues about
the same entities, which pairs replace or contradict each other?

Three relations:
  new_supersedes_old   the new finding overturns an existing one
  old_supersedes_new   an existing finding already overturns the new one -- work recorded out
                       of order (an issue that closes after the issue that corrected it)
  disputed             real tension, neither replaces the other; both stay current and are
                       marked `disputed_with`, so a reader sees the conflict instead of two
                       silently contradictory claims

--replay runs the pass over an existing run's findings, step by step, without re-extracting:
cheap enough to repeat, which is how run-to-run variance is separated from the method.
"""

import argparse
import copy
import json
import math
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import read_json, write_json  # noqa: E402
from ingest import call_claude_cli, related_keys, tokens  # noqa: E402

RELATIONS = ("new_supersedes_old", "old_supersedes_new", "disputed")


def candidates(new, findings, issue, issues, limit=30):
    """Current findings of OTHER issues sharing an entity with `new`: related issues first,
    then by distinctive-token overlap with the new claims (weighted by rarity)."""
    ents = {e for f in new for e in f["entities"]}
    pool = [f for f in findings if f["status"] == "current" and f["source"] != issue["key"]
            and set(f["entities"]) & ents]
    if len(pool) <= limit:
        return pool
    rel = related_keys(issue, issues)
    want = set().union(*(tokens(f["claim"]) for f in new))
    df = {}
    toks = {f["id"]: tokens(f["claim"]) for f in pool}
    for ts in toks.values():
        for t in ts:
            df[t] = df.get(t, 0) + 1
    n = len(pool)

    def score(f):
        s = sum(math.log(n / df[t]) for t in toks[f["id"]] & want)
        return (f["source"] in rel, s, f["settled_at"])
    chosen = {f["id"] for f in sorted(pool, key=score, reverse=True)[:limit]}
    return [f for f in pool if f["id"] in chosen]


def render(new, cands):
    line = lambda f: (f"{f['id']} ({f['source']}, recorded {f['settled_at'][:10]}, "  # noqa: E731
                      f"{f['kind']}): {f['claim']}")
    return (f"<new>\n" + "\n".join(line(f) for f in new) + "\n</new>\n\n"
            f"<existing>\n" + "\n".join(line(f) for f in cands) + "\n</existing>\n")


def validate(rels, new, cands):
    """Keep relations whose ids exist, share an entity, and come from different issues."""
    nid, cid = {f["id"]: f for f in new}, {f["id"]: f for f in cands}
    out = []
    for r in rels:
        a, b = nid.get(r.get("new")), cid.get(r.get("old"))
        ok = (a is not None and b is not None and r.get("relation") in RELATIONS
              and a["source"] != b["source"] and set(a["entities"]) & set(b["entities"]))
        out.append({**r, "valid": bool(ok),
                    "new_source": a and a["source"], "old_source": b and b["source"]})
    return out


def apply(links, by_id):
    """Apply valid links to findings (by id). Returns the number applied."""
    n = 0
    for l in links:
        if not l["valid"]:
            continue
        a, b = by_id[l["new"]], by_id[l["old"]]
        if l["relation"] == "new_supersedes_old" and b["status"] == "current":
            b["status"], b["superseded_by"] = "superseded", a["id"]
            a.setdefault("supersedes", []).append(b["id"])
        elif l["relation"] == "old_supersedes_new" and a["status"] == "current":
            a["status"], a["superseded_by"] = "superseded", b["id"]
            b.setdefault("supersedes", []).append(a["id"])
        elif l["relation"] == "disputed":
            a.setdefault("disputed_with", []).append(b["id"])
            b.setdefault("disputed_with", []).append(a["id"])
        else:
            continue
        n += 1
    return n


def state_before(findings, at, links):
    """Findings as they stood just before `at`, including this pass's earlier links."""
    prior = [copy.deepcopy(f) for f in findings if f["settled_at"] < at]
    by_id = {f["id"]: f for f in prior}
    for f in prior:
        f["status"] = "rejected" if f["status"] == "rejected" else "current"
        f.pop("superseded_by", None)
    for f in prior:                                   # the extraction call's own supersessions
        for sid in f.get("supersedes") or []:
            if sid in by_id and by_id[sid]["status"] == "current":
                by_id[sid]["status"] = "superseded"
    apply([l for l in links if l["new"] in by_id and l["old"] in by_id], by_id)
    return prior


def replay(W, args):
    findings = read_json(W / "findings.json")
    order = [r for r in read_json(W / "order.json") if not args.until or r["settled_at"] < args.until]
    issues = {p.stem: read_json(p) for p in (W / "issues").glob("*.json")}
    system = (HERE / "prompts" / "contradict.md").read_text()
    schema = (HERE / "prompts" / "contradict_schema.json").read_text()
    links, calls = [], []
    for row in order:
        new = [f for f in findings if f["source"] == row["key"] and f["settled_at"] == row["settled_at"]
               and f["status"] != "rejected"]
        if not new:
            continue
        before = state_before(findings, row["settled_at"], links)
        cands = candidates(new, before, issues[row["key"]], issues, args.candidates)
        if not cands:
            continue
        data, meta = call_claude_cli(render(new, cands), system, schema, args)
        got = validate(data.get("relations") or [], new, cands)
        for l in got:
            l["step"] = f"{row['key']}#{row.get('n', 1)}"
        links += got
        calls.append({"step": f"{row['key']}#{row.get('n', 1)}", "new": len(new),
                      "candidates": len(cands), "relations": len(got), **meta})
        print(f"{row['key']}#{row.get('n', 1)}: {len(new)} new vs {len(cands)} existing -> "
              f"{sum(l['valid'] for l in got)}/{len(got)} valid | ${meta.get('cost_usd'):.3f}", flush=True)
    write_json(args.out, {"links": links, "calls": calls,
                          "cost_usd": round(sum(c.get("cost_usd") or 0 for c in calls), 4)})
    print(f"{len(links)} relations ({sum(l['valid'] for l in links)} valid) over {len(calls)} calls, "
          f"${sum(c.get('cost_usd') or 0 for c in calls):.2f} -> {args.out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--replay", action="store_true", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--until", default=None)
    ap.add_argument("--candidates", type=int, default=30)
    ap.add_argument("--max-budget-usd", type=float, default=None)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--claude-bin", default=os.environ.get("TAM_KI_CLAUDE_BIN")
                    or os.environ.get("CLAUDE_CODE_EXECPATH") or "claude")
    args = ap.parse_args()
    replay(Path(args.workdir), args)


if __name__ == "__main__":
    main()
