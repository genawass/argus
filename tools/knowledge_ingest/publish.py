#!/usr/bin/env python3
"""Publish an ingest run's findings to TAM (TAM-866).

    python3 publish.py WORKDIR --dry-run                         # what would be sent
    python3 publish.py WORKDIR                                   # send it
    python3 publish.py WORKDIR --links links_a.json links_b.json --drop F105:F9

ingest.py writes findings.json in the workdir. This step sends it to the board over the
API, so issue reads, `tam export` and the knowledge lint see it. It is safe to re-run:

- `published.json` in the workdir maps each ingest id (F12) to its TAM finding id and
  records every link already sent. A re-run sends only what is new: findings through
  `POST /api/findings/import`, links that reach findings published earlier through
  `POST /api/findings/{id}/links`.
- With no published.json, it refuses if the board already holds findings from any of
  the run's source issues, since that usually means the run was published from another
  copy of the workdir. `--force` overrides.
- Afterwards it reads every published finding back and compares its status with the run.

`--links` applies contradiction-pass links from `contradict.py --replay` (links are already
in findings.json when ingest ran with `--contradiction-pass`). `--drop NEW:OLD` leaves out a
link judged wrong by hand.
"""

import argparse
import collections
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
from common import read_json, write_json  # noqa: E402
from contradict import apply  # noqa: E402

ALL_STATUSES = "current,superseded,rejected"


def load_links(paths, drop, order=None):
    """Valid links from one or more link files, deduplicated, `drop` removed, in step order."""
    rank = {f"{r['key']}#{r['n']}": i for i, r in enumerate(order or [])}
    drop = {tuple(d.split(":", 1)) for d in drop}
    seen, out = set(), []
    for p in paths:
        data = read_json(p)
        for link in (data["links"] if isinstance(data, dict) else data):
            key = (link["new"], link["old"], link["relation"])
            if not link.get("valid", True) or key in seen or key[:2] in drop:
                continue
            seen.add(key)
            out.append(link)
    return sorted(out, key=lambda l: rank.get(l.get("step"), len(rank)))


def prepare(findings, links):
    """The run's findings with the extra links applied, as the board should hold them."""
    records = json.loads(json.dumps(findings))
    by_id = {r["id"]: r for r in records}
    applied = apply([dict(l, valid=l.get("valid", True)) for l in links
                     if l["new"] in by_id and l["old"] in by_id], by_id)
    return records, applied


def link_keys(records):
    """Every link the records imply, as (from, to, relation), disputes once per pair."""
    out = []
    for r in records:
        out += [(r["id"], old, "supersedes") for old in r.get("supersedes") or []]
        out += [(r["id"], o, "disputed") for o in r.get("disputed_with") or [] if r["id"] < o]
    return out


def default_generated_by(W):
    models = collections.Counter()
    path = W / "calls.jsonl"
    if path.exists():
        for line in path.read_text().splitlines():
            models[json.loads(line).get("model")] += 1
    model = next((m for m, _ in models.most_common() if m), "unknown-model")
    return f"{model} knowledge_ingest {W.name}"


class Api:
    """The two calls publish needs; tests substitute a fake."""

    def get(self, path, params=None):
        return common.get(path, params)

    def post(self, path, body):
        return common.post(path, body)


CITE = re.compile(r"\bF\d+\b")


def cites(record, known_ids, issue_text):
    """The tokens in a claim that refer to ingest findings, for the board to renumber.

    Claims are written against the ingest's own numbering (what each step was shown), and
    board ids differ once anything else has been added to the board. "F1" or "F821" in an
    issue's own text means something else (a fold, a filter), so a token the source issue
    contains is left alone."""
    return sorted({t for t in CITE.findall(record.get("claim") or "")
                   if t in known_ids and t not in issue_text})


def issue_texts(W):
    out = {}
    for p in (Path(W) / "issues").glob("*.json"):
        i = json.loads(p.read_text())
        out[i["key"]] = " ".join([i.get("title") or "", i.get("body") or ""] +
                                 [c.get("body") or "" for c in i.get("comments") or []])
    return out


def board_only(W, records, ids, api):
    """Append findings added on the board directly (by a person, not by ingest) to `records`.

    Without this, later steps never see them: a person's correction (F524, 2026-12-02) could
    be contradicted by the next step that reads the issue it corrects. Only findings on
    issues in the snapshot are taken; each gets the next ingest id and is mapped to its
    board id, so it is never published back."""
    keys = {p.stem for p in (Path(W) / "issues").glob("*.json")}
    back = {v: k for k, v in ids.items()}
    added = []
    for f in sorted(api.get("/api/findings", {"status": ALL_STATUSES}), key=lambda f: f["id"]):
        tid = int(str(f["id"]).lstrip("Ff"))
        if tid in back or f["issue"] not in keys:
            continue
        fid = f"F{len(records) + 1}"
        rec = {"id": fid, "entities": f["entities"], "kind": f["kind"], "claim": f["claim"],
               "quote": f["quote"], "source": f["issue"], "settled_at": f["observed_at"],
               "status": f["status"], "supersedes": [back[s] for s in f.get("supersedes") or []
                                                     if s in back],
               "checks": {"board_only": True, "tam_id": tid}}
        records.append(rec)
        ids[fid], back[tid] = tid, fid
        added.append(fid)
    return added


def publish(W, records, api, generated_by, force=False, dry_run=False, log=print, adopt=False):
    state = read_json(W / "published.json") or {"api": os.environ.get("TAM_API_URL"),
                                                 "ids": {}, "links": []}
    ids, sent = state["ids"], {tuple(x) for x in state["links"]}
    by_id = {r["id"]: r for r in records}
    new = [r for r in records if r["id"] not in ids]
    batch = {r["id"] for r in new}
    sources = sorted({r["source"] for r in records})
    links = [k for k in link_keys(records) if k[0] in by_id and k[1] in by_id]
    cross = [k for k in links if k not in sent and not (k[0] in batch and k[1] in batch)]
    log(f"{len(records)} findings from {len(sources)} issues: {len(new)} to import, "
        f"{len(records) - len(new)} already published; {len(cross)} links to send separately")
    if dry_run:
        return {"import": len(new), "links": len(cross), "mismatches": [], "adopted": []}

    if not ids and not force:
        held = [k for k in sources if api.get("/api/findings", {"issue": k, "status": ALL_STATUSES,
                                                              "limit": 1})]
        if held:
            raise SystemExit(f"the board already holds findings from {', '.join(held[:5])}"
                             f"{' ...' if len(held) > 5 else ''} and this workdir has no "
                             f"published.json; re-run with --force if that is expected")

    actor = os.environ.get("TAM_ACTOR")
    if new:
        texts, all_ids = issue_texts(W), {r["id"] for r in records}
        send = []
        for r in new:
            c = cites(r, all_ids, texts.get(r["source"], ""))
            send.append({**r, "cites": c} if c else r)
        res = api.post("/api/findings/import", {"records": send, "generated_by": generated_by,
                                                "actor": actor, "known": ids})
        ids.update({k: int(v) for k, v in res["ids"].items()})
        sent.update(k for k in links if k[0] in batch and k[1] in batch)
        state["links"] = sorted(sent)
        write_json(W / "published.json", state)        # before anything else can fail
        log(f"imported {res['imported']} findings")

    for a, b, relation in cross:
        if (a, b, relation) in sent:
            continue
        api.post(f"/api/findings/{ids[a]}/links", {"to": ids[b], "relation": relation,
                                                  "actor": actor})
        sent.add((a, b, relation))
        state["links"] = sorted(sent)
        write_json(W / "published.json", state)
    if cross:
        log(f"linked {len(cross)} pairs across publishes")

    status, sup_by = {}, {}
    for k in sources:
        for f in api.get("/api/findings", {"issue": k, "status": ALL_STATUSES}):
            status[int(str(f["id"]).lstrip("Ff"))] = f["status"]
            sup_by[int(str(f["id"]).lstrip("Ff"))] = f.get("superseded_by")
    adopted = []
    if adopt:
        # The board is where people review findings: a finding they superseded or rejected
        # there after it was published is retired here too, so later steps stop seeing it
        # as current. Anything else that differs is still a mismatch to report.
        back = {v: k for k, v in ids.items()}
        for r in records:
            got = status.get(ids.get(r["id"]))
            if r.get("status", "current") == "current" and got in ("superseded", "rejected"):
                r["status"] = got
                if got == "superseded" and sup_by.get(ids[r["id"]]) in back:
                    r["superseded_by"] = back[sup_by[ids[r["id"]]]]
                adopted.append(r["id"])
        if adopted:
            log(f"adopted {len(adopted)} status change(s) made on the board: {', '.join(adopted[:10])}")
        imported = board_only(W, records, ids, api)
        if imported:
            state["ids"] = ids
            # Their links are already on the board.
            sent.update(k for k in link_keys(records) if k[0] in imported or k[1] in imported)
            state["links"] = sorted(sent)
            write_json(W / "published.json", state)
            log(f"took in {len(imported)} finding(s) added directly on the board: "
                f"{', '.join(imported[:10])}")
            adopted += imported
    mismatches = [{"id": r["id"], "tam": f"F{ids[r['id']]}", "expected": r.get("status", "current"),
                   "got": status.get(ids[r["id"]])}
                  for r in records if not (r.get("checks") or {}).get("board_only")
                  and status.get(ids[r["id"]]) != r.get("status", "current")]
    for m in mismatches:
        log(f"status mismatch: {m['id']} (TAM {m['tam']}) expected {m['expected']}, got {m['got']}")
    log(f"verified {len(records) - len(mismatches)}/{len(records)} statuses on the board")
    return {"import": len(new), "links": len(cross), "mismatches": mismatches, "adopted": adopted}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--links", nargs="*", default=[], help="contradiction-pass link files")
    ap.add_argument("--drop", nargs="*", default=[], metavar="NEW:OLD",
                    help="links to leave out, as written in the link file (e.g. F105:F9)")
    ap.add_argument("--generated-by", default=None, help="default: model and workdir name")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="publish into issues that already have findings")
    ap.add_argument("--adopt-board", action="store_true",
                    help="retire findings people superseded or rejected on the board, in findings.json")
    args = ap.parse_args()
    if args.adopt_board and args.links:
        sys.exit("--adopt-board writes findings.json; run it without --links")
    W = Path(args.workdir)
    findings = read_json(W / "findings.json")
    if not findings:
        sys.exit(f"no findings.json in {W}")
    links = load_links(args.links, args.drop, read_json(W / "order.json"))
    records, applied = prepare(findings, links)
    if args.links:
        print(f"applied {applied} of {len(links)} links from {', '.join(args.links)}")
    if not args.dry_run:
        common.require_env()
    res = publish(W, records, Api(), args.generated_by or default_generated_by(W),
                  force=args.force, dry_run=args.dry_run, adopt=args.adopt_board)
    if res["adopted"]:
        write_json(W / "findings.json", records)
    sys.exit(1 if res["mismatches"] else 0)


if __name__ == "__main__":
    main()
