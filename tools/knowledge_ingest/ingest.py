#!/usr/bin/env python3
"""Incremental knowledge ingest: one model call per settled issue, in settle order.

    python3 ingest.py WORKDIR --backend dry                     # write prompts, call nothing
    python3 ingest.py WORKDIR --backend claude-cli --model M    # the real run (resumable)

Each step is one settle event (see fetch.py). The call sees the issue as it was at that
moment -- comments, status moves and metric points up to the settle time -- plus the
entity's findings accumulated so far, exactly as an incremental job in production would;
nothing is re-read. Params are shown only if they were last set at or before the step (see
params_as_of); targets are shown as definitions only, since their met/not-met status is
today's. Every proposed finding is checked mechanically before it can be shown to a later
call:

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
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import KINDS, SCANNER, SETTLED, norm, numbers_in, read_json, write_json  # noqa: E402

KINDS_ALL = KINDS + ("pitfall",)
MAX_ISSUE_CHARS = 60000


def params_as_of(issue, cutoff=None):
    """Params whose value at `cutoff` is known: those last set at or before it.

    The param table keeps only each name's latest value, but every set_params call writes
    an audit event naming the params it set. A param whose last setting is at or before the
    cutoff therefore still holds the value it had then. One set later had its value at the
    cutoff overwritten, or did not exist yet; either way it is unknown and is left out. A
    param with no setting event at all is left out too: its time cannot be established.

    Showing current params at every step was the leak behind TAM-852's F112, a claim that
    a fix "shipped" taken from params written after the step (TAM-855).
    """
    params = issue.get("params") or {}
    if cutoff is None:
        return dict(params)
    last_set = {}
    for e in issue.get("history") or []:
        if e.get("field") != "params" or not e.get("at"):
            continue
        for name in (e.get("new") or "").split(","):
            name = name.strip()
            if name and e["at"] > last_set.get(name, ""):
                last_set[name] = e["at"]
    return {k: v for k, v in params.items() if k in last_set and last_set[k] <= cutoff}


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
    params = params_as_of(issue, cutoff)
    if params:
        parts += ["", "PARAMS: " + json.dumps(params, ensure_ascii=False)]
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
    # Same cutoff as the digest: a later param value must not "verify" a number either.
    return numbers_in(json.dumps(params_as_of(issue, cutoff)) + json.dumps(pts))


STOP = set("""this that with from were have been they them their there which when what will would
could should also into only than then over under after before about while where these those such
each more most some other same does done using used issue issues finding findings result results
because between against without within still being both very much many make made""".split())
TOKEN_RE = re.compile(r"[a-z0-9_][a-z0-9_.\-/]{2,}")


def tokens(text):
    """Distinctive tokens: job ids, config keys, numbers, rare words. Not plain short words."""
    out = set()
    for t in TOKEN_RE.findall((text or "").lower()):
        t = t.strip(".-/")
        if len(t) < 4 or t in STOP:
            continue
        if t.isalpha() and len(t) < 6:
            continue
        out.add(t)
    return out


def related_keys(issue, issues):
    """The issue, its parent, its siblings under that parent, its subtasks and its links."""
    keys = {issue["key"]}
    parent = issue.get("parent")
    if parent:
        keys.add(parent)
        keys |= {k for k, i in issues.items() if i.get("parent") == parent}
    keys |= {s["key"] if isinstance(s, dict) else s for s in issue.get("subtasks") or []}
    keys |= {l.get("to") for l in issue.get("links") or [] if l.get("to")}
    return keys


def select_findings(findings, issue, issues, limit, text):
    """The current findings this step should see, at most `limit` (0 = all, as in v0).

    v0 showed every current finding for the issue's entities, so the prompt grew with the
    knowledge base: up to 215 findings and ~94k characters on late steps (TAM-856). The
    selection keeps what supersession needs most -- findings from related issues, where a
    later issue usually overturns an earlier one -- and fills the rest by distinctive-token
    overlap with the issue text, weighted by rarity across the pool.
    """
    ents = set(issue["entities"])
    pool = [f for f in findings if f["status"] == "current" and set(f["entities"]) & ents]
    if limit <= 0 or len(pool) <= limit:
        return pool
    rel = related_keys(issue, issues)
    structural = sorted((f for f in pool if f["source"] in rel),
                        key=lambda f: f["settled_at"], reverse=True)[:limit]
    chosen = {f["id"] for f in structural}
    want = tokens(text)
    df = {}
    toks = {f["id"]: tokens(f["claim"]) for f in pool}
    for ts in toks.values():
        for t in ts:
            df[t] = df.get(t, 0) + 1
    n = len(pool)
    scored = sorted(((sum(math.log(n / df[t]) for t in toks[f["id"]] & want), f["settled_at"], f["id"])
                     for f in pool if f["id"] not in chosen), reverse=True)
    for score, _, fid in scored:
        if len(chosen) >= limit or score <= 0:
            break
        chosen.add(fid)
    # Stable order (by id, i.e. by time) so the same findings render the same way each step.
    return [f for f in pool if f["id"] in chosen]


def shown_findings(selected):
    """Selected findings, compact, for the prompt."""
    lines = [f"{f['id']} [{f['kind']}] ({', '.join(f['entities'])}; {f['source']}): {f['claim']}"
             for f in selected]
    return "\n".join(lines) or "(none yet)"


def build_prompt(issue, findings, row, issues=None, limit=0):
    ents = issue["entities"]
    text = digest(issue, row["settled_at"])
    selected = select_findings(findings, issue, issues or {}, limit, text)
    n = row.get("n", row.get("settle_n", 1))
    again = (" This issue was ingested before: findings already taken from it are in "
             "<findings>; add only what is new or changed." if n > 1 else "")
    if row.get("kind") == "quiet" and row.get("status") in SETTLED:
        # Comments added after the issue settled: in review awaiting a decision, or closed.
        again += (f" The issue is {row['status'].upper()}, and comments were added after it "
                  "settled. Record only what those later comments establish that the findings "
                  "already taken from it do not -- corrections, re-measurements, diagnoses, "
                  "traps actually hit -- not plans, open questions or provisional guesses.")
    elif row.get("kind") == "quiet":
        # TAM-857: a quiet-period step on an issue that has not settled.
        again += (" The issue is still OPEN: its comments went quiet, but the work is not "
                  "closed. Record only what its comments have established -- measured "
                  "results, disproved hypotheses, traps actually hit -- not plans, open "
                  "questions or provisional guesses.")
    return (f"Entities this issue touches: {', '.join(ents)}.{again}\n\n"
            f"<findings>\n{shown_findings(selected)}\n</findings>\n\n"
            f"<issue>\n{text}\n</issue>\n")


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


RESTATE_JACCARD = 0.5


def restated(claim, key, settled_at, ents, findings):
    """The current finding from an earlier step of the same issue that `claim` restates, or None.

    An issue ingested twice (a quiet point, then its settle) is shown its own earlier findings
    and told not to repeat them, yet the model often re-records one with a detail or two
    more: 58 such pairs on the board on 2026-12-02. Distinctive-token Jaccard >= 0.5 between
    findings of one issue caught them without a false match in a sample; 0.4-0.5 mixed in
    different claims about the same run, so the bar stays at 0.5.
    """
    want = tokens(claim)
    if not want:
        return None
    best, score = None, RESTATE_JACCARD
    for f in findings:
        if (f.get("source") != key or f["status"] != "current" or f.get("settled_at", "") >= settled_at
                or not set(f["entities"]) & set(ents)):
            continue
        have = tokens(f["claim"])
        j = len(want & have) / len(want | have) if have else 0
        if j >= score:
            best, score = f["id"], j
    return best


def check(raw, issue, findings, ctx_numbers, text_norm, settled_at=None):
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
    checks = {"quote_ok": quote_ok, "numbers_unverified": unverified,
              "supersedes_invalid": bad_sup, "entities_dropped":
              sorted(set(raw.get("entities") or []) - set(ents))}
    # A restatement of the issue's own earlier finding replaces it, so one version stays current.
    if status == "current" and settled_at:
        old = restated(raw.get("claim"), issue["key"], settled_at, ents, findings)
        if old:
            checks["restates"] = old
            if old not in good_sup:
                good_sup.append(old)
    return ents, status, checks, good_sup


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    ap.add_argument("--backend", choices=["dry", "claude-cli"], required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--until", default=None, help="only issues settled before this ISO time")
    ap.add_argument("--limit", type=int, default=None, help="process at most N more issues")
    ap.add_argument("--context-limit", type=int, default=40,
                    help="most prior findings shown per step; 0 shows all (v0 behaviour)")
    ap.add_argument("--max-budget-usd", type=float, default=None, help="per call")
    ap.add_argument("--max-run-usd", type=float, default=None,
                    help="stop before the next step once this run has spent this much (TAM-868)")
    ap.add_argument("--contradiction-pass", action="store_true",
                    help="after each step, run contradict.py's focused pass (TAM-858)")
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
    issues = {p.stem: read_json(p) for p in (W / "issues").glob("*.json")}
    processed = set(read_json(W / "processed.json", []))
    done_now = 0
    spent = 0.0

    for row in order:
        key = row["key"]
        step = f"{key}#{row.get('n', row.get('settle_n', 1))}"
        if step in processed and args.backend != "dry":
            continue
        if args.limit is not None and done_now >= args.limit:
            break
        if args.max_run_usd is not None and spent >= args.max_run_usd:
            print(f"stopped at the run ceiling: ${spent:.2f} of ${args.max_run_usd:.2f}")
            break
        issue = read_json(W / "issues" / f"{key}.json")
        prompt = build_prompt(issue, findings, row, issues, args.context_limit)
        shown = len(select_findings(findings, issue, issues, args.context_limit,
                                    digest(issue, row["settled_at"])))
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
            ents, status, checks, sup = check(raw, issue, findings, ctx, text_norm, row["settled_at"])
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
        pass_links = []
        if args.contradiction_pass:
            # Imported here: contradict imports this module.
            import contradict
            new = [f for f in findings if f["source"] == key and f["settled_at"] == row["settled_at"]
                   and f["status"] == "current"]
            cands = contradict.candidates(new, findings, issue, issues) if new else []
            if cands:
                rel, pmeta = call_claude_cli(contradict.render(new, cands),
                                             (HERE / "prompts" / "contradict.md").read_text(),
                                             (HERE / "prompts" / "contradict_schema.json").read_text(), args)
                pass_links = contradict.validate(rel.get("relations") or [], new, cands)
                contradict.apply(pass_links, {f["id"]: f for f in findings})
                meta["pass_cost_usd"] = pmeta.get("cost_usd")
        spent += (meta.get("cost_usd") or 0) + (meta.get("pass_cost_usd") or 0)
        processed.add(step)
        write_json(W / "findings.json", findings)
        write_json(W / "processed.json", sorted(processed))
        with open(W / "calls.jsonl", "a") as fh:
            fh.write(json.dumps({"step": step, "key": key, "settled_at": row["settled_at"],
                                 "prompt_chars": len(system) + len(prompt),
                                 "shown": shown, "context_limit": args.context_limit,
                                 "proposed": len(data.get("findings") or []),
                                 "accepted": added, "pass_links": pass_links, **meta}) + "\n")
        u = meta.get("usage") or {}
        print(f"{step}: {added}/{len(data.get('findings') or [])} accepted | "
              f"in {u.get('input_tokens')} (+cache {u.get('cache_read_input_tokens')}) "
              f"out {u.get('output_tokens')} | ${meta.get('cost_usd')} | {meta['wall_s']}s")
        done_now += 1


if __name__ == "__main__":
    main()
