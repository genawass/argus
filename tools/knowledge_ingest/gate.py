#!/usr/bin/env python3
"""Prepare and summarise the TAM-852 gate.

    python3 gate.py WORKDIR sample [--n 50]   # precision sample -> review.md (judge by hand)
    python3 gate.py WORKDIR cases             # recall of the 7 rediscovery cases
    python3 gate.py WORKDIR cost              # tokens, cost and time
    python3 gate.py WORKDIR summary           # all of it, plus review.json verdicts if present
    python3 gate.py WORKDIR context           # context-selector check against an unbounded run
    python3 gate.py WORKDIR supersession --links L.json ...   # vs the 15 hand-page entries

Precision is judged by a person (or a reviewer who did not write the findings), not by
this script: it only draws a fixed-seed sample and lays each finding next to its source.
Record verdicts in WORKDIR/review.json as {"F12": "ok" | "wrong" | "partial", ...}.
"""

import argparse
import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import norm, read_json  # noqa: E402
from ingest import digest  # noqa: E402


def same_entity(entity, entities):
    """Match an entity label with or without its prefix: the pilot runs predate the
    2026-12-02 rename (navy -> data/navy), and new runs use the prefixed names."""
    bare = lambda e: e.split("/", 1)[-1]  # noqa: E731
    return entity in entities or bare(entity) in {bare(e) for e in entities}


def load(W):
    return read_json(W / "findings.json", []), read_json(W / "order.json", [])


def sample(W, n):
    findings, _ = load(W)
    accepted = [f for f in findings if f["status"] != "rejected"]
    pick = sorted(random.Random(852).sample(accepted, min(n, len(accepted))),
                  key=lambda f: int(f["id"][1:]))
    out = [f"# Precision sample: {len(pick)} of {len(accepted)} accepted findings", "",
           "Judge each: is the claim stated in the source, attributed to the right issue, "
           "and are its numbers exact? Record ok / partial / wrong in review.json.", ""]
    for f in pick:
        text = digest(read_json(W / "issues" / f"{f['source']}.json"), f["settled_at"])
        i = norm(text).find(norm(f["quote"]))
        ctx = norm(text)[max(0, i - 250): i + len(norm(f["quote"])) + 250] if i >= 0 else "(quote not found)"
        out += [f"## {f['id']} [{f['kind']}] {', '.join(f['entities'])} — {f['source']} ({f['status']})",
                "", f"**Claim:** {f['claim']}", "", f"**Quote:** {f['quote']}", "",
                f"**Unverified numbers:** {', '.join(f['checks']['numbers_unverified']) or 'none'}", "",
                f"<details><summary>source context</summary>\n\n{ctx}\n\n</details>", ""]
    (W / "review.md").write_text("\n".join(out) + "\n")
    print(f"review.md: {len(pick)} findings")


def cases(W):
    findings, order = load(W)
    first_settle = {}              # first ingest step of any kind (settle or quiet)
    for r in order:
        first_settle.setdefault(r["key"], r["settled_at"])
    cfg = read_json(HERE / "cases.json")["cases"]
    rows = []
    for c in cfg:
        rx = re.compile(c["keywords"], re.I)
        hits = [f for f in findings if f["source"] in c["earlier"] and same_entity(c["entity"], f["entities"])
                and f["status"] != "rejected" and rx.search((f["claim"] or "") + " " + (f["quote"] or ""))]
        later_created = min(read_json(W / "issues" / f"{k}.json")["created_at"] for k in c["later"])
        earlier_settled = min((first_settle[k] for k in c["earlier"] if k in first_settle), default=None)
        in_time = bool(earlier_settled and earlier_settled < later_created)
        # A capture only helps if the finding existed before the later issue was created.
        caught = [f for f in hits if f["settled_at"] < later_created]
        rows.append({"id": c["id"], "captured": bool(hits), "in_time": in_time,
                     "caught_in_time": bool(caught),
                     "earlier_settled": earlier_settled, "later_created": later_created,
                     "findings": [f"{f['id']}: {f['claim']}" for f in hits]})
    for r in rows:
        print(f"{r['id']:22} captured={r['captured']!s:5} in_time={r['in_time']!s:5} "
              f"(earlier settled {r['earlier_settled']}, later created {r['later_created']})")
        for h in r["findings"][:3]:
            print("    ", h[:160])
    cap = sum(r["captured"] for r in rows)
    useful = sum(r["caught_in_time"] for r in rows)
    print(f"captured {cap}/{len(rows)}; captured and available before the later issue started "
          f"{useful}/{len(rows)}; not available in time for any incremental system "
          f"{sum(not r['in_time'] for r in rows)}/{len(rows)}")
    return rows


def cost(W):
    calls = [json.loads(l) for l in (W / "calls.jsonl").read_text().splitlines() if l.strip()]
    ok = [c for c in calls if "error" not in c]
    tok = lambda c, k: (c.get("usage") or {}).get(k) or 0  # noqa: E731
    tin = sum(tok(c, "input_tokens") + tok(c, "cache_read_input_tokens")
              + tok(c, "cache_creation_input_tokens") for c in ok)
    tout = sum(tok(c, "output_tokens") for c in ok)
    usd = sum(c.get("cost_usd") or 0 for c in ok)
    wall = sum(c.get("wall_s") or 0 for c in ok)
    print(f"calls {len(ok)} ok, {len(calls) - len(ok)} errors | input {tin:,} tok "
          f"(incl. cache), output {tout:,} tok | ${usd:.2f} | wall {wall / 60:.1f} min | "
          f"per issue: {tin // max(len(ok), 1):,} in, {tout // max(len(ok), 1):,} out")
    return {"calls": len(ok), "input_tokens": tin, "output_tokens": tout, "usd": usd}


def pool_before(findings, at):
    """Findings as they stood just before `at`: later ones dropped, statuses rewound."""
    import copy
    prior = [copy.deepcopy(f) for f in findings if f["settled_at"] < at]
    for f in prior:
        f["status"] = "rejected" if f["status"] == "rejected" else "current"
    by_id = {f["id"]: f for f in prior}
    for f in prior:
        for sid in f.get("supersedes") or []:
            if sid in by_id:
                by_id[sid]["status"] = "superseded"
    return prior


def context(W, limits):
    """Offline check of the context selector (TAM-856), from an unbounded run's findings.

    For every supersession that run made, would the superseded finding still have been
    shown at the step that superseded it, under each cap? Also: how many findings each step
    would see. No model calls.
    """
    from ingest import select_findings
    findings, order = load(W)
    issues = {p.stem: read_json(p) for p in (W / "issues").glob("*.json")}
    rows = {(r["key"], r["settled_at"]): r for r in order}
    pairs = [(old, new) for new in findings for old in findings
             if old["id"] in (new.get("supersedes") or [])]
    for lim in limits:
        kept, sizes = 0, []
        for old, new in pairs:
            issue = read_json(W / "issues" / f"{new['source']}.json")
            text = digest(issue, new["settled_at"])
            sel = select_findings(pool_before(findings, new["settled_at"]), issue, issues, lim, text)
            kept += old["id"] in {f["id"] for f in sel}
        for (key, at), r in rows.items():
            issue = read_json(W / "issues" / f"{key}.json")
            sizes.append(len(select_findings(pool_before(findings, at), issue, issues, lim,
                                             digest(issue, at))))
        sizes.sort()
        print(f"limit {lim or 'all':>3}: superseded finding still visible {kept}/{len(pairs)} | "
              f"shown per step median {sizes[len(sizes) // 2]}, max {sizes[-1]}")


def step_links(findings):
    """The extraction call's own supersessions, as links."""
    by = {f["id"]: f for f in findings}
    return [{"new": f["id"], "old": s, "relation": "new_supersedes_old", "valid": True}
            for f in findings for s in f.get("supersedes") or [] if s in by]


def supersession(W, link_files):
    """Cross-issue supersession/dispute recall against the 15 hand-page entries (TAM-858).

    Scores the extraction call's own links, then each contradiction-pass links file on top
    of them. Lists every cross-issue link so its precision can be judged by hand.
    """
    findings, _ = load(W)
    by = {f["id"]: f for f in findings}
    entries = read_json(HERE / "supersessions.json")["entries"]

    def score(links):
        cross = [l for l in links if l["valid"] and by[l["new"]]["source"] != by[l["old"]]["source"]]
        hit = {}
        for e in entries:
            rx = re.compile(e["keywords"], re.I)
            for l in cross:
                s = {by[l["new"]]["source"], by[l["old"]]["source"]}
                if (s & set(e["a"]) and s & set(e["b"]) and len(s) == 2
                        and rx.search(by[l["new"]]["claim"] + " " + by[l["old"]]["claim"])):
                    hit.setdefault(e["id"], []).append(l)
        return cross, hit

    base = step_links(findings)
    runs = [("extraction only", base)]
    for path in link_files:
        runs.append((f"+ pass {Path(path).name}", base + read_json(path)["links"]))
    for name, links in runs:
        cross, hit = score(links)
        rel = {}
        for l in cross:
            rel[l["relation"]] = rel.get(l["relation"], 0) + 1
        print(f"{name:28} cross-issue links {len(cross):3} {rel} | hand entries hit "
              f"{len(hit)}/{len(entries)}: {', '.join(sorted(hit))}")
    return runs


def summary(W):
    findings, _ = load(W)
    st = {s: sum(f["status"] == s for f in findings) for s in ("current", "superseded", "rejected")}
    kinds = {k: sum(f["kind"] == k and f["status"] != "rejected" for f in findings)
             for k in ("result", "ruled_out", "supersedes", "pitfall")}
    print(f"findings {len(findings)}: {st} | accepted by kind {kinds}")
    print(f"unverified numbers on accepted: "
          f"{sum(bool(f['checks']['numbers_unverified']) for f in findings if f['status'] != 'rejected')}")
    rv = read_json(W / "review.json")
    if rv:
        v = list(rv.values())
        print(f"precision (judged {len(v)}): ok {v.count('ok')}, partial {v.count('partial')}, "
              f"wrong {v.count('wrong')} -> strict {v.count('ok') / len(v):.0%}, "
              f"lenient {(v.count('ok') + v.count('partial')) / len(v):.0%}")
    cases(W)
    cost(W)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("cmd", choices=["sample", "cases", "cost", "summary", "context", "supersession"])
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--limits", default="0,20,30,40,60", help="context: caps to compare")
    ap.add_argument("--links", nargs="*", default=[], help="supersession: contradiction-pass outputs")
    a = ap.parse_args()
    W = Path(a.workdir)
    {"sample": lambda: sample(W, a.n), "cases": lambda: cases(W),
     "cost": lambda: cost(W), "summary": lambda: summary(W),
     "context": lambda: context(W, [int(x) for x in a.limits.split(",")]),
     "supersession": lambda: supersession(W, a.links)}[a.cmd]()


if __name__ == "__main__":
    main()
