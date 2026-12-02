"""Knowledge lint: deterministic checks the nightly digest runs (TAM-860).

Two families, both pure reads, no model:

Findings lint -- is what the board has learned (tam/core/findings.py) still true?
  source_reopened    a current finding whose source issue was reopened or
                     cancelled after the finding was read from it
  metric_moved       a current `result` quoting a summary metric's value (same
                     issue, name and source) that has since changed to a value
                     none of its numbers match
  entity_behind      an entity with issues closed since its newest finding
  unverified_shown   an unverified finding that open issues' reads are handing out
                     (the brief selection, tam/core/findings.py), most-shown first
  disputed           `disputed` pairs nobody has reviewed since they were linked

Dataset provenance -- is each run reading the data it thinks it is? This is the
TAM-846 lesson: navy's canonical copy (`..._fixed`, TAM-86) was deleted and the
pre-fix copy restored under the old name, and nothing noticed for three weeks.
  canonical_missing  an entity's registered canonical dataset does not exist
  path_missing       a run's data path no longer exists
  deprecated         a run reads a directory marked deprecated
  not_canonical      a run on a registered entity reads another copy
  fingerprint        a run's `dataset_sha256` differs from the registered one

The dataset registry lives in config.json, because nothing on the board records
"this is navy's dataset" today. Keys are entity labels:

  "datasets": {
    "data/navy": {"canonical": "/mnt/datasets/data/detection/project_2d_navy_v6_non_dup_0.97_fixed",
             "since": "2026-08-20", "source": "TAM-86",
             "sha256": null, "allowed": [], "deprecated": []}
  },
  "dataset_roots": {"/workspace/data/detection": "/mnt/datasets/data/detection",
                    "": "/mnt/datasets/data/detection"}

`dataset_roots` maps the paths runs record (container mounts, or paths relative
to a data root) onto paths this host can check; "" is the root for relative
paths. The dataset directory is the first component under the root.

`run()` takes `as_of`, and a filesystem object, so a replay can ask what the
lint would have said on a past date against what the disk looked like then.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from .clock import utcnow
from .core import findings as findings_mod

RECENT_DAYS = 14          # closed runs this recent are still checked
LIMIT = 25                # per check, so one bad night cannot drown the digest

# Param names that hold a dataset path. Anything else that happens to contain a
# path (weights, workdirs, logs) is not a dataset and is not checked.
DATA_PARAM = re.compile(r"^(data|dataset|datasets|data_dir|dataset_dir|data_yaml|[a-z0-9]+_data)$")
FINGERPRINT_PARAM = "dataset_sha256"
DEPRECATED_MARK = "DEPRECATED"
NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


class LocalFS:
    """What the lint needs from the disk. Replays pass their own."""

    def exists(self, path):
        return os.path.exists(path)

    def marked_deprecated(self, directory):
        return os.path.exists(os.path.join(directory, DEPRECATED_MARK))


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts):
    return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def run(svc, as_of=None, fs=None):
    as_of = as_of or utcnow()
    if len(as_of) == 10:
        as_of += "T23:59:59Z"
    fs = fs or LocalFS()
    cfg = svc.config
    return {
        "as_of": as_of,
        "findings": findings_lint(svc.conn, as_of, shown=findings_mod.unverified_shown(svc)),
        "provenance": provenance_lint(svc.conn, as_of, getattr(cfg, "datasets", None) or {},
                                      getattr(cfg, "dataset_roots", None) or {}, fs),
    }


# ------------------------------------------------------------------ findings


def findings_lint(conn, as_of, shown=None):
    if not _has_table(conn, "finding"):
        return None          # schema not migrated here: say nothing rather than fail
    q = lambda sql, *a: conn.execute(sql, a).fetchall()

    source_reopened = [
        {"finding": r["id"], "issue": r["issue_key"], "claim": r["claim"],
         "from": r["old_value"], "to": r["new_value"], "at": r["at"]}
        for r in q(
            "SELECT f.id, f.issue_key, f.claim, e.old_value, e.new_value, e.at FROM finding f "
            "JOIN event e ON e.id = (SELECT e2.id FROM event e2 WHERE e2.issue_id = f.issue_id "
            "     AND e2.kind='transitioned' AND e2.field='status' AND e2.at <= ? "
            "     ORDER BY e2.at DESC, e2.id DESC LIMIT 1) "
            "WHERE f.status='current' AND e.at > f.observed_at "
            "AND coalesce(f.verified_at, '') < e.at "
            "AND (e.new_value='cancelled' OR (e.old_value IN ('done','cancelled') "
            "     AND e.new_value NOT IN ('done','cancelled'))) "
            "ORDER BY e.at DESC LIMIT ?", as_of, LIMIT)
    ]

    metric_moved = []
    rows = q("SELECT f.id, f.issue_key, f.claim, f.quote, f.observed_at FROM finding f "
             "WHERE f.status='current' AND f.kind='result' ORDER BY f.id")
    latest = {}       # issue -> {metric name: newest row as of as_of}
    for f in rows:
        if f["issue_key"] not in latest:
            newest = {}
            # Summary values only: a metric with a step is a training curve, and
            # a later epoch is not news about a finding quoting an earlier one.
            # One series per (name, source): an issue often holds several jobs'
            # values for the same metric, and one job's number says nothing about
            # another's.
            for m in q("SELECT m.name, m.source, m.value, m.at FROM metric m JOIN issue i ON i.id=m.issue_id "
                       "WHERE i.key=? AND m.step IS NULL AND m.at <= ? ORDER BY m.at, m.id",
                       f["issue_key"], as_of):
                newest.setdefault((m["name"], m["source"]), []).append(m)
            latest[f["issue_key"]] = newest
        text = f"{f['claim']} {f['quote']}"
        claimed = NUMBER.findall(text)
        for series in latest[f["issue_key"]].values():
            m = series[-1]
            if m["at"] <= f["observed_at"]:
                continue
            if not re.search(rf"(?<!\w){re.escape(m['name'])}(?!\w)", text, re.I):
                continue
            # The finding must quote this series as it stood when the finding was
            # read: its value then is among the claimed numbers, and it has since
            # changed.
            before = [x["value"] for x in series if x["at"] <= f["observed_at"]]
            if not before or not any(_same(before[-1], n) for n in claimed):
                continue
            if m["value"] == before[-1]:
                continue
            if not any(_same(m["value"], n) for n in claimed):
                metric_moved.append({"finding": f["id"], "issue": f["issue_key"],
                                     "claim": f["claim"], "metric": m["name"],
                                     "value": m["value"], "at": m["at"]})
    metric_moved = metric_moved[:LIMIT]

    entity_behind = []
    for r in q("SELECT fe.entity, max(f.observed_at) AS last FROM finding_entity fe "
               "JOIN finding f ON f.id = fe.finding_id GROUP BY fe.entity ORDER BY fe.entity"):
        closed = [x["key"] for x in q(
            "SELECT i.key FROM issue i JOIN issue_label il ON il.issue_id=i.id "
            "JOIN label l ON l.id=il.label_id WHERE l.name=? AND i.closed_at > ? "
            "AND i.closed_at <= ? ORDER BY i.closed_at", r["entity"], r["last"], as_of)]
        if closed:
            entity_behind.append({"entity": r["entity"], "last_finding": r["last"],
                                  "closed": len(closed), "issues": closed[:10]})

    # Unverified findings open issues are being shown (shown: {finding id: [issue keys]},
    # from core.findings.unverified_shown). Not every unverified finding: that count only grows.
    claims = {}
    if shown:
        marks = ",".join("?" * len(shown))
        claims = {r["id"]: r for r in q(f"SELECT id, issue_key, claim FROM finding WHERE id IN ({marks})",
                                        *shown)}
    unverified_shown = sorted(
        ({"finding": i, "issue": claims[i]["issue_key"], "claim": claims[i]["claim"],
          "shown_on": sorted(keys)} for i, keys in (shown or {}).items() if i in claims),
        key=lambda x: (-len(x["shown_on"]), x["finding"]))

    disputed = [dict(r) for r in q(
        "SELECT l.from_id AS a, l.to_id AS b, fa.claim AS a_claim, fb.claim AS b_claim, "
        "l.reason, l.created_at FROM finding_link l "
        "JOIN finding fa ON fa.id=l.from_id JOIN finding fb ON fb.id=l.to_id "
        "WHERE l.relation='disputed' AND fa.status='current' AND fb.status='current' "
        "AND coalesce(fa.verified_at,'') < l.created_at AND coalesce(fb.verified_at,'') < l.created_at "
        "ORDER BY l.created_at LIMIT ?", LIMIT)]

    return {"source_reopened": source_reopened, "metric_moved": metric_moved,
            "entity_behind": entity_behind, "unverified_shown": unverified_shown[:LIMIT],
            "unverified_shown_total": len(unverified_shown),
            "disputed": disputed}


def _places(x):
    x = repr(float(x)) if not isinstance(x, str) else x
    return len(x.split(".")[1].rstrip("0")) if "." in x else 0


def _same(value, text):
    """True when the two agree at the coarser precision ("0.857" ~ 0.8572).

    A percentage reading of a fraction counts too ("33.6" ~ 0.336).
    """
    try:
        v, t = float(value), float(text)
    except ValueError:
        return False
    for cand in (v, v * 100):
        places = min(_places(cand), _places(text))
        if round(cand, places) == round(t, places):
            return True
    return False


# ---------------------------------------------------------------- provenance


def resolve(path, roots):
    """Map a recorded path onto (host path, dataset directory) or (None, None).

    The dataset directory is the first component under the matching root, so
    `project_x/data.yaml` and `/workspace/data/detection/project_x/labels` both
    belong to `<root>/project_x`.
    """
    if not path or not isinstance(path, str):
        return None, None
    p = path.strip()
    best = None
    for prefix, host in roots.items():
        if prefix and (p == prefix or p.startswith(prefix.rstrip("/") + "/")):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, host)
    if best:
        rest = p[len(best[0].rstrip("/")):].lstrip("/")
        host = best[1]
    elif not p.startswith("/") and "" in roots:
        rest, host = p, roots[""]
    elif p.startswith("/"):
        # An absolute host path: it is its own dataset dir only if it sits under
        # a known host root.
        for host in sorted(set(roots.values()), key=len, reverse=True):
            if p.startswith(host.rstrip("/") + "/"):
                rest = p[len(host.rstrip("/")):].lstrip("/")
                break
        else:
            return p, None
    else:
        return None, None
    parts = PurePosixPath(rest).parts
    if not parts:
        return None, None
    return str(PurePosixPath(host, *parts)), str(PurePosixPath(host, parts[0]))


def _open_or_recent(conn, as_of):
    """Issues that are open as of `as_of`, or closed within RECENT_DAYS of it.

    Status is reconstructed from transition events so a replay sees the board as
    it was, not as it is.
    """
    recent = _iso(_parse(as_of) - timedelta(days=RECENT_DAYS))
    rows = conn.execute(
        "SELECT i.id, i.key, i.created_at, ("
        "  SELECT e.new_value FROM event e WHERE e.issue_id=i.id AND e.kind='transitioned'"
        "  AND e.field='status' AND e.at <= ? ORDER BY e.at DESC, e.id DESC LIMIT 1) AS st, ("
        "  SELECT e.at FROM event e WHERE e.issue_id=i.id AND e.kind='transitioned'"
        "  AND e.field='status' AND e.at <= ? ORDER BY e.at DESC, e.id DESC LIMIT 1) AS st_at "
        "FROM issue i WHERE i.created_at <= ?", (as_of, as_of, as_of)).fetchall()
    out = {}
    for r in rows:
        closed = r["st"] in ("done", "cancelled")
        if not closed or (r["st_at"] or "") >= recent:
            out[r["id"]] = r["key"]
    return out


def provenance_lint(conn, as_of, registry, roots, fs):
    flags = []
    canon = {}
    for entity, spec in sorted(registry.items()):
        c = (spec or {}).get("canonical")
        if not c:
            continue
        _, cdir = resolve(c, roots)
        cdir = cdir or c.rstrip("/")
        canon[entity] = {**spec, "dir": cdir}
        if not fs.exists(cdir):
            flags.append({"check": "canonical_missing", "entity": entity, "path": cdir,
                          "source": spec.get("source"),
                          "detail": f"{entity}'s canonical dataset does not exist"})

    scope = _open_or_recent(conn, as_of)
    if not scope:
        return flags
    marks = ",".join("?" * len(scope))
    labels = {}
    for r in conn.execute(f"SELECT il.issue_id, l.name FROM issue_label il JOIN label l "
                          f"ON l.id=il.label_id WHERE il.issue_id IN ({marks})", tuple(scope)):
        labels.setdefault(r["issue_id"], set()).add(r["name"])
    params = conn.execute(f"SELECT issue_id, name, value, at FROM param WHERE issue_id IN ({marks}) "
                          f"AND at <= ? ORDER BY issue_id, name", (*scope, as_of)).fetchall()

    for p in params:
        key = scope[p["issue_id"]]
        ents = sorted(labels.get(p["issue_id"], set()) & set(canon))
        if p["name"] == FINGERPRINT_PARAM:
            for e in ents:
                want = canon[e].get("sha256")
                if want and p["value"] != want:
                    flags.append({"check": "fingerprint", "issue": key, "entity": e,
                                  "param": p["name"], "value": p["value"],
                                  "detail": f"dataset_sha256 differs from {e}'s registered fingerprint"})
            continue
        if not DATA_PARAM.match(p["name"]):
            continue
        value = p["value"].strip()
        if not value.startswith("/") and ("/" not in value or " " in value or "," in value):
            continue            # a dataset name or a sentence, not a path
        host, ddir = resolve(value, roots)
        if not host:
            continue
        base = {"issue": key, "param": p["name"], "value": p["value"], "path": ddir or host}
        if any("deprecated" in part.lower() for part in PurePosixPath(host).parts) or (
                ddir and fs.marked_deprecated(ddir)) or any(
                ddir == resolve(d, roots)[1] for e in ents for d in canon[e].get("deprecated", [])):
            flags.append({**base, "check": "deprecated", "detail": "reads a directory marked deprecated"})
            continue
        missing = not fs.exists(host)
        flagged = False
        for e in ents:
            spec = canon[e]
            if spec.get("since") and p["at"] < spec["since"]:
                continue        # recorded before this copy became canonical
            allowed = {spec["dir"]} | {resolve(a, roots)[1] or a for a in spec.get("allowed", [])}
            if ddir and ddir not in allowed:
                flags.append({**base, "check": "not_canonical", "entity": e,
                              "canonical": spec["dir"], "source": spec.get("source"),
                              "detail": f"{e} run reads {PurePosixPath(ddir).name}, "
                                        f"not the canonical {PurePosixPath(spec['dir']).name}"
                                        + ("; that path no longer exists" if missing else "")})
                flagged = True
        # A missing path is only reported where the lint knows where the data
        # lives: a registered entity, or a path already on this host. A mapped
        # container or relative path for anything else may be on node-local disk.
        on_host = value.startswith("/") and not any(
            k and value.startswith(k.rstrip("/") + "/") for k in roots)
        if missing and not flagged and (ents or on_host):
            flags.append({**base, "check": "path_missing", "detail": "data path does not exist"})
    order = ("canonical_missing", "fingerprint", "not_canonical", "deprecated", "path_missing")
    flags.sort(key=lambda f: (order.index(f["check"]), f.get("issue", ""), f.get("param", "")))
    return flags[: LIMIT * 2]


# ----------------------------------------------------------------- rendering


def render(lint):
    """Markdown for the digest's two sections; empty when there is nothing to say."""
    if not lint:
        return []
    out = []
    f = lint.get("findings")
    if f:
        rows = []
        by_issue = {}
        for x in f["source_reopened"]:
            by_issue.setdefault((x["issue"], x["from"], x["to"], x["at"]), []).append(x)
        for (issue, frm, to, when), xs in by_issue.items():
            ids = ", ".join(f"F{x['finding']}" for x in xs)
            what = _short(xs[0]["claim"], 60) if len(xs) == 1 else f"{len(xs)} findings"
            rows.append(f"  {issue:<10} {frm}->{to} {when[:10]} after it was read: {ids} ({what})")
        for x in f["metric_moved"]:
            rows.append(f"  F{x['finding']:<5} {x['issue']:<9} {x['metric']} is now "
                        f"{x['value']:g} ({x['at'][:10]}): {_short(x['claim'])}")
        for x in f["entity_behind"]:
            rows.append(f"  {x['entity']:<15} {x['closed']} issue(s) closed since its newest "
                        f"finding ({x['last_finding'][:10]}): {', '.join(x['issues'])}")
        for x in f["disputed"]:
            rows.append(f"  F{x['a']} vs F{x['b']:<4} disputed, awaiting review: "
                        f"{_short(x['a_claim'], 50)} / {_short(x['b_claim'], 50)}")
        if f.get("unverified_shown_total"):
            top = ", ".join(f"F{x['finding']} ({len(x['shown_on'])})" for x in f["unverified_shown"][:5])
            rows.append(f"  {f['unverified_shown_total']} unverified finding(s) shown on open issues; "
                        f"most shown: {top}")
        if rows:
            out += [f"## Knowledge lint ({len(rows)})", ""] + rows + [""]
    p = lint.get("provenance") or []
    if p:
        out += [f"## Dataset provenance ({len(p)})", ""]
        for x in p:
            who = x.get("issue") or x.get("entity")
            out.append(f"  {who:<10} {x['check']:<17} {x['detail']}")
            out.append(f"             {x.get('path') or x.get('value')}")
        out.append("")
    return out


def _short(text, n=80):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def counts(lint):
    """(findings flagged, provenance flags) for the digest summary line."""
    if not lint:
        return 0, 0
    f = lint.get("findings") or {}
    nf = len({x["finding"] for k in ("source_reopened", "metric_moved") for x in f.get(k, [])}
             | {x[s] for x in f.get("disputed", []) for s in ("a", "b")})
    return nf, len(lint.get("provenance") or [])
