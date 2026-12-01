#!/usr/bin/env python3
"""Incremental knowledge ingest: one model call per settled issue, in settle order.

    python3 ingest.py WORKDIR --backend dry                     # write prompts, call nothing
    python3 ingest.py WORKDIR --backend claude-cli --model M    # the real run (resumable)

Each step is one settle event (see fetch.py). The call sees the issue as it was at that
moment -- comments, status moves and metric points up to the settle time -- plus the
entity's findings accumulated so far, exactly as an incremental job in production would;
nothing is re-read. Params carry no timestamp and are shown as they are now (a small leak);
targets are shown as definitions only, since their met/not-met status is today's. Every proposed finding is checked
mechanically before it can be shown to a later call:

  quote_ok        the quote appears verbatim (whitespace/case-insensitive) in the issue
  numbers         every number in the claim appears in the issue (as of the step) or its metrics/params
  supersedes      referenced ids exist, are current, and belong to the same entity
  entities        the issue actually carries the entity

A finding failing the quote or entity check is kept with status "rejected" (the precision
gate counts it) but never shown to later calls. Supersession is applied only when valid.

Writes under WORKDIR: findings.json, calls.jsonl (usage, cost, timing), processed.json,
and for --backend dry, prompts/<KEY>.txt.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import KINDS, SCANNER, norm, numbers_in, read_json, write_json  # noqa: E402

KINDS_ALL = KINDS + ("pitfall",)
MAX_ISSUE_CHARS = 60000


def digest(issue, cutoff=None):
    """The issue as the model sees it at `cutoff`. The quote check runs against this text."""
    upto = (lambda t: True) if cutoff is None else (lambda t: (t or "") <= cutoff)
    parts = [f"KEY: {issue['key']}", f"TITLE: {issue['title']}",
             f"TYPE: {issue.get('type')}" + (f"  (as of {cutoff})" if cutoff else ""),
             f"LABELS: {', '.join(issue.get('labels') or [])}",
             f"PARENT: {issue.get('parent') or '-'}", "", "BODY:", issue.get("body") or ""]
    moves = [e for e in issue.get("history") or []
             if e.get("kind") == "transitioned" and upto(e.get("at"))]
    if moves:
        parts += ["", "STATUS HISTORY:"]
        parts += [f"- {e['at']} {e.get('actor')}: {e.get('old')} -> {e.get('new')}"
                  + (f" ({e['note']})" if e.get("note") else "") for e in moves]
    if issue.get("params"):
        parts += ["", "PARAMS: " + json.dumps(issue["params"], ensure_ascii=False)]
    latest = {}
    for m in sorted(issue.get("metrics_all") or [], key=lambda m: (m.get("at") or "", m.get("step") or -1)):
        if upto(m.get("at")):
            latest[m["name"]] = m.get("value")
    if latest:
        parts += ["", "LATEST METRICS: " + json.dumps(latest, ensure_ascii=False)]
    for t in issue.get("targets") or []:
        parts.append(f"TARGET: {t.get('metric')} {t.get('op')} {t.get('value')}")
    comments = [c for c in issue.get("comments") or []
                if c.get("author") != SCANNER and upto(c.get("created_at"))]
    if comments:
        parts += ["", "COMMENTS:"]
        for c in comments:
            parts += [f"--- {c['created_at']} {c['author']}", c["body"].rstrip()]
    text = "\n".join(parts)
    if len(text) > MAX_ISSUE_CHARS:
        text = text[:MAX_ISSUE_CHARS] + "\n[... truncated ...]"
    return text


def numeric_context(issue, cutoff=None):
    pts = [m for m in issue.get("metrics_all") or [] if cutoff is None or (m.get("at") or "") <= cutoff]
    return numbers_in(json.dumps(issue.get("params") or {}) + json.dumps(pts))


def shown_findings(findings, entities):
    """Current, accepted findings for these entities, compact, for the prompt."""
    lines = []
    for f in findings:
        if f["status"] != "current" or not set(f["entities"]) & set(entities):
            continue
        lines.append(f"{f['id']} [{f['kind']}] ({', '.join(f['entities'])}; {f['source']}): {f['claim']}")
    return "\n".join(lines) or "(none yet)"


def build_prompt(issue, findings, row):
    ents = issue["entities"]
    again = (f" This is settle {row['settle_n']} of {row['settles']}: findings already taken "
             f"from this issue are in <findings>; add only what is new or changed."
             if row.get("settle_n", 1) > 1 else "")
    return (f"Entities this issue touches: {', '.join(ents)}.{again}\n\n"
            f"<findings>\n{shown_findings(findings, ents)}\n</findings>\n\n"
            f"<issue>\n{digest(issue, row['settled_at'])}\n</issue>\n")


def call_claude_cli(prompt, system, schema, args):
    cmd = [args.claude_bin, "-p", "--output-format", "json", "--json-schema", schema,
           "--system-prompt", system, "--tools", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence"]
    if args.model:
        cmd += ["--model", args.model]
    if args.max_budget_usd:
        cmd += ["--max-budget-usd", str(args.max_budget_usd)]
    # An empty working directory: no project CLAUDE.md, nothing for the model to read.
    with tempfile.TemporaryDirectory(prefix="ki-") as cwd:
        t0 = time.time()
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, cwd=cwd,
                              timeout=args.timeout)
        wall = time.time() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr[-500:] or proc.stdout[-500:]}")
    out = json.loads(proc.stdout)
    data = out.get("structured_output")
    if data is None:
        data = json.loads(out.get("result") or "{}")
    meta = {"usage": out.get("usage"), "cost_usd": out.get("total_cost_usd"),
            "duration_ms": out.get("duration_ms"), "wall_s": round(wall, 1),
            "model": out.get("model") or args.model, "is_error": out.get("is_error")}
    return data, meta


def check(raw, issue, findings, ctx_numbers, text_norm):
    by_id = {f["id"]: f for f in findings}
    ents = [e for e in raw.get("entities") or [] if e in issue["entities"]]
    quote_ok = bool(raw.get("quote")) and norm(raw["quote"]) in text_norm
    # A number is verified if it appears anywhere in the issue as of this step (or in its
    # recorded params/metrics). What this catches is arithmetic -- "a gap of 0.086" when the
    # issue gave 0.90 and 0.814 -- which the prompt forbids and a reader cannot trace.
    known = numbers_in(text_norm) | ctx_numbers
    unverified = sorted(n for n in numbers_in(raw.get("claim")) if n not in known)
    bad_sup, good_sup = [], []
    for sid in raw.get("supersedes") or []:
        old = by_id.get(sid)
        if old and old["status"] == "current" and set(old["entities"]) & set(ents):
            good_sup.append(sid)
        else:
            bad_sup.append(sid)
    status = "current" if quote_ok and ents and raw.get("kind") in KINDS_ALL else "rejected"
    return ents, status, {"quote_ok": quote_ok, "numbers_unverified": unverified,
                          "supersedes_invalid": bad_sup, "entities_dropped":
                          sorted(set(raw.get("entities") or []) - set(ents))}, good_sup


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--backend", choices=["dry", "claude-cli"], required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--until", default=None, help="only issues settled before this ISO time")
    ap.add_argument("--limit", type=int, default=None, help="process at most N more issues")
    ap.add_argument("--max-budget-usd", type=float, default=None, help="per call")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--claude-bin", default=os.environ.get("TAM_KI_CLAUDE_BIN")
                    or os.environ.get("CLAUDE_CODE_EXECPATH") or "claude")
    args = ap.parse_args()

    W = Path(args.workdir)
    order = read_json(W / "order.json")
    if order is None:
        sys.exit("run fetch.py first")
    if args.until:
        order = [r for r in order if r["settled_at"] < args.until]
    system = (HERE / "prompts" / "ingest.md").read_text()
    schema = (HERE / "prompts" / "schema.json").read_text()
    findings = read_json(W / "findings.json", [])
    processed = set(read_json(W / "processed.json", []))
    done_now = 0

    for row in order:
        key = row["key"]
        step = f"{key}#{row.get('settle_n', 1)}"
        if step in processed and args.backend != "dry":
            continue
        if args.limit is not None and done_now >= args.limit:
            break
        issue = read_json(W / "issues" / f"{key}.json")
        prompt = build_prompt(issue, findings, row)
        if args.backend == "dry":
            (W / "prompts").mkdir(parents=True, exist_ok=True)
            (W / "prompts" / f"{step.replace('#', '_')}.txt").write_text(system + "\n\n" + prompt)
            print(f"{step}: prompt {len(system) + len(prompt)} chars")
            done_now += 1
            continue

        try:
            data, meta = call_claude_cli(prompt, system, schema, args)
        except Exception as err:  # record and stop: a resumable run, not a silent gap
            with open(W / "calls.jsonl", "a") as fh:
                fh.write(json.dumps({"step": step, "error": str(err)[:800]}) + "\n")
            sys.exit(f"{step}: {err}")

        text_norm = norm(digest(issue, row["settled_at"]))
        ctx = numeric_context(issue, row["settled_at"])
        added = 0
        for raw in data.get("findings") or []:
            ents, status, checks, sup = check(raw, issue, findings, ctx, text_norm)
            fid = f"F{len(findings) + 1}"
            findings.append({"id": fid, "entities": ents or raw.get("entities") or [],
                             "kind": raw.get("kind"), "claim": raw.get("claim"),
                             "quote": raw.get("quote"), "source": key,
                             "settled_at": row["settled_at"], "status": status,
                             "supersedes": sup, "checks": checks})
            if status == "current":
                added += 1
                for sid in sup:
                    old = next(f for f in findings if f["id"] == sid)
                    old["status"], old["superseded_by"] = "superseded", fid
        processed.add(step)
        write_json(W / "findings.json", findings)
        write_json(W / "processed.json", sorted(processed))
        with open(W / "calls.jsonl", "a") as fh:
            fh.write(json.dumps({"step": step, "key": key, "settled_at": row["settled_at"],
                                 "prompt_chars": len(system) + len(prompt),
                                 "proposed": len(data.get("findings") or []),
                                 "accepted": added, **meta}) + "\n")
        u = meta.get("usage") or {}
        print(f"{step}: {added}/{len(data.get('findings') or [])} accepted | "
              f"in {u.get('input_tokens')} (+cache {u.get('cache_read_input_tokens')}) "
              f"out {u.get('output_tokens')} | ${meta.get('cost_usd')} | {meta['wall_s']}s")
        done_now += 1


if __name__ == "__main__":
    main()
