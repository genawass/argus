"""The daily digest: what the 08:00 checkpoint is built on.

Generation is deliberately dependency-free and offline. It runs from a systemd
timer whether or not an agent is available, so the record of "what the board
looked like this morning" never has a gap.
"""

import json
import re
from datetime import date, datetime

from .clock import parse_date, shift, today, utcnow
from . import lint as lint_mod
from . import providers
from .core import IssueFilter
from .core import queue
from .core.workflow import BACKWARD_MOVES, NO_REASON
from .db import tx
from .models import NEGATIVE_LABEL

# Human prompts per issue come from session transcripts, which the digest host
# does not have; tools/session_analysis/publish_prompt_counts.py records them as
# this metric. An issue needing this many prompts is worth a look.
STEERING_METRIC = "human_prompts"
STEERING_MIN = 5

SECTION_TITLES = [
    ("overdue", "Overdue"),
    ("due_today", "Due today"),
    ("due_this_week", "Due this week"),
    ("in_progress", "In progress"),
    ("next_up", "Next up"),
    ("blocked", "Blocked"),
    ("stale", "Stale"),
    ("triage", "Triage queue"),
    ("closed_recently", "Closed since last digest"),
]


# tools/knowledge_ingest/run.py (TAM-868) writes its last run here. The digest only
# reads it: the core stays model-free, and the ingest job runs off-core.
INGEST_STALE_HOURS = 36


def ingest_report(config, now):
    """The last knowledge-ingest run, or None when ingest has never run on this host."""
    path = config.data_dir / "ingest" / "last_run.json"
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    finished = report.get("finished_at") or report.get("started_at") or ""
    hours = (_ts(now) - _ts(finished)).total_seconds() / 3600 if finished else None
    report["stale"] = hours is None or hours > INGEST_STALE_HOURS
    return report


def _ts(iso):
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ")


def render_ingest(r):
    """Markdown for the knowledge-ingest section; empty when ingest has never run."""
    if not r:
        return []
    new = r.get("findings_new") or {}
    pub = r.get("published") or {}
    out = ["## Knowledge ingest", ""]
    out.append(f"  last run {r.get('finished_at', '?')}: {r.get('steps_done', 0)} step(s), "
               f"${r.get('cost_usd', 0):.2f} of ${r.get('max_run_usd') or 0:.2f}; "
               f"{new.get('current', 0)} new finding(s), {new.get('rejected', 0)} rejected; "
               f"{pub.get('findings', 0)} published, {pub.get('links', 0)} link(s)")
    if r.get("steps_pending"):
        why = " (stopped at the cost ceiling)" if r.get("stopped_at_ceiling") else ""
        out.append(f"  {r['steps_pending']} step(s) still waiting{why}")
    if pub.get("mismatches"):
        out.append(f"  {pub['mismatches']} finding status(es) differ on the board")
    if r.get("error"):
        out.append(f"  > FAILED: {r['error']}")
    if r.get("stale"):
        out.append(f"  > No run in over {INGEST_STALE_HOURS}h: check `systemctl --user status tam-ingest`")
    out.append("")
    return out


_SCAN_CHANGE = re.compile(r"^\[scan\] (\S+) changed \S+ -> (\S+)")


def _newly_stale(stale, since, stale_days):
    """Split stale issues into those that crossed the threshold since `since`, and the rest.

    Like stopped jobs, "every open issue untouched for a week" only grows (344 on
    2026-12-02, 230 of them in review), so the digest lists the issues that went
    stale since the last one and counts the rest by status. Touching an issue resets
    it; if it goes quiet again it is listed again a week later.
    """
    from datetime import timedelta, timezone
    at = datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    edge = (at - timedelta(days=stale_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    new = [i for i in stale if (i.get("updated_at") or "") >= edge]
    by_status = {}
    for i in stale:
        if (i.get("updated_at") or "") < edge:
            by_status[i["status"]] = by_status.get(i["status"], 0) + 1
    return new, {"count": sum(by_status.values()), "by_status": by_status}


def _stale_older_line(older):
    parts = ", ".join(f"{n} {st}" for st, n in sorted(older["by_status"].items(), key=lambda x: -x[1]))
    return f"  {older['count']} quiet longer, already reported: {parts} (`tam list --stale 7`)"


def _jobs_needing_attention(svc, watches, since):
    """Watches that stopped, failed or went missing since `since`, on open issues.

    A watch keeps its last state forever, so "every watch in a bad state" grows
    without bound (641 by 2026-12-02, most on closed issues or ended weeks ago).
    The digest reports what is new since the last one. When a watch entered its
    state comes from the scanner's change comment; a job that had already ended
    when it was first watched dates from the watch's creation. Returns
    (new ones, with `ended_at`; count of older ones on open issues).
    """
    bad = [w for w in watches if (w["state"] or "") in providers.ATTENTION]
    if not bad:
        return [], 0
    status = dict(svc.conn.execute("SELECT key, status FROM issue"))
    bad = [w for w in bad if status.get(w["issue"]) not in ("done", "cancelled")]
    entered = {}
    rows = svc.conn.execute(
        "SELECT i.key, c.body, c.created_at FROM comment c JOIN issue i ON i.id = c.issue_id"
        " WHERE c.author = 'scanner' AND c.body LIKE '[scan] %' ORDER BY c.created_at")
    for key, body, at in rows:
        m = _SCAN_CHANGE.match(body)
        if m:
            entered[(key, m.group(1), m.group(2))] = at          # newest wins
    new, older = [], 0
    for w in bad:
        at = entered.get((w["issue"], f"{w['provider']}:{w['ref']}", w["state"]), w["created_at"])
        if at >= since:
            new.append({**w, "ended_at": at})
        else:
            older += 1
    new.sort(key=lambda w: w["ended_at"])
    return new, older


def _days_between(a, b):
    return (date.fromisoformat(a) - date.fromisoformat(b)).days


def build(svc, run_date=None):
    """Assemble today's digest payload. Pure read -- writes nothing."""
    tz = svc.config.timezone
    run_date = parse_date(run_date, "date") or today(tz).isoformat()
    week_end = shift(run_date, 7)

    def issues(**kw):
        return svc.list_issues(IssueFilter(**kw))

    overdue = [
        {**i.to_dict(), "days_late": _days_between(run_date, i.due_date)}
        for i in issues(due_before=run_date, sort="due_date")
    ]
    due_today = [i.to_dict() for i in issues(due_on=run_date, sort="priority")]
    due_week = [
        i.to_dict()
        for i in issues(due_after=run_date, sort="due_date")
        if i.due_date <= week_end
    ]

    in_progress = [i.to_dict() for i in issues(status=("in_progress",), sort="priority")]

    blocked = []
    for i in issues(is_blocked=True, sort="priority"):
        blockers = svc.blockers(i.key)
        reason = None
        if not blockers:
            for e in reversed(svc.history(i.key)):
                if e.kind == "transitioned" and e.new_value == "blocked":
                    reason = e.note
                    break
        blocked.append({
            **i.to_dict(),
            "blocked_by": [
                {"key": b.to_key, "title": b.to_title, "status": b.to_status}
                for b in blockers
            ],
            "reason": reason,
        })

    stale_all = [i.to_dict() for i in issues(stale_days=svc.config.stale_days, sort="updated_at")]

    # "Triage" means nobody has made a decision about it yet: still in backlog,
    # no due date, priority left at the default.
    triage = [
        i.to_dict()
        for i in issues(status=("backlog",), sort="created_at")
        if not i.due_date and i.priority == "p2"
    ]

    # Targets and watches: what the board is measured against, and what is
    # currently running for it.
    targets = [t for t in svc.evaluate_targets() if t["status"] != "met"]
    watches = svc.list_watches()

    previous = previous_run(svc, run_date)
    since = previous["generated_at"] if previous else None
    since_or_day = since or (shift(run_date, -1) + "T00:00:00Z")
    attention, ended_earlier = _jobs_needing_attention(svc, watches, since_or_day)
    stale, stale_older = _newly_stale(stale_all, since_or_day, svc.config.stale_days)
    closed_recently = _closed_since(svc, since or (run_date + "T00:00:00Z"))
    moves_back = _unexplained_moves(svc, since or (shift(run_date, -7) + "T00:00:00Z"))
    steering = _steering(svc)
    knowledge = lint_mod.run(svc, as_of=payload_as_of(run_date))
    ingest = ingest_report(svc.config, utcnow())

    counts = svc.stats()

    # A container is an issue other issues hang off. It reads as in_progress
    # only because its children are, so counting it as work in progress
    # overstates the WIP and makes the limit meaningless. The rule lives in
    # core.queue so the digest, the pull queue and the board agree on it.
    containers = queue.container_keys(svc)
    wip = sum(1 for i in in_progress if i["key"] not in containers)

    # What should start next, and what is stopping the rest.
    pull = svc.next_up()
    payload = {
        "date": run_date,
        "generated_at": utcnow(),
        "timezone": tz,
        "sections": {
            "overdue": overdue,
            "due_today": due_today,
            "due_this_week": due_week,
            "in_progress": in_progress,
            "next_up": pull["ready"],
            "blocked": blocked,
            "stale": stale,
            "triage": triage,
            "closed_recently": closed_recently,
        },
        "pull": pull,
        "counts": counts,
        "wip": {"count": wip, "limit": svc.config.wip_limit,
                "over": wip > svc.config.wip_limit},
        "stale_days": svc.config.stale_days,
        "targets_unmet": targets,
        "moves_back_unexplained": moves_back,
        "steering": steering,
        "knowledge_lint": knowledge,
        "knowledge_ingest": ingest,
        "watches": watches,
        "watches_needing_attention": attention,
        "watches_ended_earlier": ended_earlier,
        "stale_older": stale_older,
        "deltas": _deltas(counts, previous),
        "previous_date": previous["date"] if previous else None,
    }
    payload["summary"] = _summary(payload)
    return payload


def payload_as_of(run_date):
    """Lint as of now for today's digest, end of day for a past one."""
    now = utcnow()
    return now if now[:10] <= run_date else run_date + "T23:59:59Z"


def _closed_since(svc, since):
    rows = svc.conn.execute(
        "SELECT i.key, i.title, i.status, i.priority, i.closed_at, EXISTS("
        "  SELECT 1 FROM issue_label il JOIN label l ON l.id = il.label_id"
        "  WHERE il.issue_id = i.id AND l.name = ?) AS negative "
        "FROM issue i WHERE i.closed_at IS NOT NULL AND i.closed_at >= ? "
        "ORDER BY i.closed_at DESC LIMIT 50",
        (NEGATIVE_LABEL, since),
    ).fetchall()
    return [{**dict(r), "negative": bool(r["negative"])} for r in rows]


def _unexplained_moves(svc, since):
    """Backward moves made since `since` that carry no reason (see workflow.py)."""
    rows = svc.conn.execute(
        "SELECT issue_key, actor, old_value, new_value, at FROM event "
        "WHERE kind='transitioned' AND field='status' AND note=? AND at >= ? "
        "ORDER BY at DESC LIMIT 100",
        (NO_REASON, since),
    ).fetchall()
    return [
        {"issue": r["issue_key"], "actor": r["actor"], "from": r["old_value"],
         "to": r["new_value"], "at": r["at"]}
        for r in rows if (r["old_value"], r["new_value"]) in BACKWARD_MOVES
    ]


def _steering(svc, limit=10):
    """Open leaf issues whose latest human_prompts metric is at or over the threshold.

    Containers are excluded, as they are from WIP: an epic's working window spans
    every child's sessions, so a large count there says nothing about steering.
    """
    containers = queue.container_keys(svc)
    rows = svc.conn.execute(
        "SELECT key, title, status, priority, value, at FROM ("
        "  SELECT i.key, i.title, i.status, i.priority, m.value, m.at, ROW_NUMBER() OVER ("
        "    PARTITION BY i.id ORDER BY m.at DESC, m.id DESC) AS rn "
        "  FROM metric m JOIN issue i ON i.id = m.issue_id "
        "  WHERE m.name = ? AND i.status NOT IN ('done','cancelled')"
        ") WHERE rn = 1 AND value >= ? ORDER BY value DESC, key LIMIT ?",
        (STEERING_METRIC, STEERING_MIN, limit + len(containers)),
    ).fetchall()
    return [{"key": r["key"], "title": r["title"], "status": r["status"],
             "priority": r["priority"], "prompts": int(r["value"]), "at": r["at"]}
            for r in rows if r["key"] not in containers][:limit]


def _deltas(counts, previous):
    if not previous:
        return None
    old = previous.get("counts", {})
    out = {"open": counts["open"] - old.get("open", 0)}
    for status, n in counts["by_status"].items():
        delta = n - old.get("by_status", {}).get(status, 0)
        if delta:
            out.setdefault("by_status", {})[status] = delta
    return out


def _summary(payload):
    s = payload["sections"]
    bits = []
    for key, label in (("overdue", "overdue"), ("due_today", "due today"),
                       ("blocked", "blocked"), ("stale", "stale")):
        if s[key]:
            bits.append(f"{len(s[key])} {label}")
    if payload.get("watches_needing_attention"):
        bits.append(f"{len(payload['watches_needing_attention'])} job(s) stopped or failed")
    if payload.get("moves_back_unexplained"):
        bits.append(f"{len(payload['moves_back_unexplained'])} move(s) back without a reason")
    ki = payload.get("knowledge_ingest")
    if ki and ki.get("error"):
        bits.append("knowledge ingest failed")
    elif ki and ki.get("stale"):
        bits.append("knowledge ingest has not run for over a day")
    nf, nprov = lint_mod.counts(payload.get("knowledge_lint"))
    if nprov:
        bits.append(f"{nprov} dataset provenance flag(s)")
    if nf:
        bits.append(f"{nf} finding(s) to recheck")
    return ", ".join(bits) or "nothing needs attention"


# ------------------------------------------------------------------ persistence


def previous_run(svc, before_date):
    row = svc.conn.execute(
        "SELECT run_date, generated_at, payload_json FROM digest_run "
        "WHERE run_date < ? ORDER BY run_date DESC LIMIT 1",
        (before_date,),
    ).fetchone()
    if not row:
        return None
    payload = json.loads(row["payload_json"])
    return {"date": row["run_date"], "generated_at": row["generated_at"], **payload}


def get_run(svc, run_date):
    row = svc.conn.execute(
        "SELECT * FROM digest_run WHERE run_date=?", (run_date,)
    ).fetchone()
    if not row:
        return None
    return {
        "date": row["run_date"],
        "generated_at": row["generated_at"],
        "reviewed_at": row["reviewed_at"],
        "review_notes": row["review_notes"],
        "payload": json.loads(row["payload_json"]),
    }


def save(svc, payload, write_files=True):
    """Persist the digest run and optionally write the markdown/json files."""
    body = json.dumps(payload, indent=2, sort_keys=True)
    with tx(svc.conn):
        svc.conn.execute(
            "INSERT INTO digest_run(run_date, generated_at, payload_json)"
            " VALUES (?,?,?) ON CONFLICT(run_date) DO UPDATE SET"
            " generated_at=excluded.generated_at, payload_json=excluded.payload_json",
            (payload["date"], payload["generated_at"], body),
        )
    written = []
    if write_files:
        out = svc.config.digest_path
        out.mkdir(parents=True, exist_ok=True)
        md = out / f"{payload['date']}.md"
        js = out / f"{payload['date']}.json"
        md.write_text(render_markdown(payload))
        js.write_text(body + "\n")
        written = [str(md), str(js)]
    return written


def mark_reviewed(svc, run_date, notes=None):
    with tx(svc.conn):
        cur = svc.conn.execute(
            "UPDATE digest_run SET reviewed_at=?, review_notes=? WHERE run_date=?",
            (utcnow(), notes, run_date),
        )
    return cur.rowcount > 0


# -------------------------------------------------------------------- rendering


def _line(item, show=None):
    key = item["key"]
    # "->" marks an issue that fits inside its lane's remaining WIP; everything
    # else in Next up is queued behind a full lane, which is worth seeing.
    mark = "->" if item.get("pullable") else ("  " if "pullable" in item else "")
    bits = [f"{mark}{'' if mark else '  '}{key:<10} {item['priority']}  {item['title']}"]
    extra = []
    if show == "days_late":
        extra.append(f"{item['days_late']}d late")
    elif item.get("due_date"):
        extra.append(f"due {item['due_date']}")
    if item.get("assignee"):
        extra.append(f"@{item['assignee']}")
    if item.get("blocked_by"):
        extra.append("blocked by " + ", ".join(b["key"] for b in item["blocked_by"]))
    elif item.get("reason"):
        extra.append(f"reason: {item['reason']}")
    if item.get("labels"):
        extra.append(" ".join(f"#{l}" for l in item["labels"]))
    if extra:
        bits.append("             " + " · ".join(extra))
    return "\n".join(bits)


def render_markdown(payload):
    s = payload["sections"]
    out = [
        f"# TAM Daily — {payload['date']}",
        "",
        f"_{payload['summary']}_  ",
        f"generated {payload['generated_at']} ({payload['timezone']})",
        "",
    ]

    older = payload.get("stale_older") or {}
    for key, title in SECTION_TITLES:
        items = s[key]
        if key == "stale" and not items and older.get("count"):
            out += [f"## {title} (0)", "", _stale_older_line(older), ""]
            continue
        if not items:
            continue
        note = ""
        if key == "stale":
            note = f" (went quiet for {payload['stale_days']}d since the last digest)"
        if key == "next_up":
            pullable = (payload.get("pull") or {}).get("pullable_now", 0)
            note = f" ({pullable} can start now, {len(items)} queued)"
            out.append(f"## {title}{note}")
        else:
            out.append(f"## {title}{note} ({len(items)})")
        out.append("")
        for item in items:
            if key == "closed_recently":
                mark = "  [negative result]" if item.get("negative") else ""
                out.append(f"  {item['key']:<10} {item['status']:<10} {item['title']}{mark}")
            else:
                out.append(_line(item, show="days_late" if key == "overdue" else None))
        if key == "stale" and older.get("count"):
            out.append(_stale_older_line(older))
        out.append("")

    pull = payload.get("pull") or {}
    starved = pull.get("starved") or []
    if starved:
        out.append(f"## Lanes with room and nothing queued ({len(starved)})")
        out.append("")
        for s in starved:
            lane = s["lane"] if s["lane"] != queue.NO_EPIC else "(no epic)"
            head = f"  {lane:<10} {s['headroom']} slot(s) free"
            if s["candidate"]:
                c = s["candidate"]
                out.append(f"{head} · {s['backlog_count']} in backlog, "
                           f"top {c['key']} {c['priority']} {c['title']}")
            else:
                out.append(f"{head} · nothing in backlog either")
        out.append("")

    attention = payload.get("watches_needing_attention") or []
    earlier = payload.get("watches_ended_earlier") or 0
    if attention or earlier:
        out.append(f"## Jobs needing attention ({len(attention)})")
        out.append("")
        for w in attention:
            out.append(f"  {w['issue']:<10} {w['provider']}:{w['ref']}  ->  {w['state']}"
                       f"  ({(w.get('ended_at') or '')[:16].replace('T', ' ')})")
        if earlier:
            out.append(f"  {earlier} older ended job(s) on open issues, already reported "
                       f"(`tam watch list` for all)")
        out.append("")

    unmet = payload.get("targets_unmet") or []
    if unmet:
        out.append(f"## Targets not met ({len(unmet)})")
        out.append("")
        for t in unmet:
            actual = "no data" if t["actual"] is None else f"{t['actual']:.4f}"
            gap = "" if t["gap"] in (None, 0.0) else f"  (gap {t['gap']:+.4f})"
            out.append(f"  {t['issue']:<10} {t['metric']:<12} "
                       f"{t['op']} {t['value']}   actual {actual}{gap}")
        out.append("")

    back = payload.get("moves_back_unexplained") or []
    if back:
        out.append(f"## Moves back without a reason ({len(back)})")
        out.append("")
        out.append("  Waiting on a human is `review` or `blocked` with a reason, not `todo`.")
        for m in back:
            out.append(f"  {m['issue']:<10} {m['from']}->{m['to']}  by {m['actor']}  {m['at']}")
        out.append("")

    steering = payload.get("steering") or []
    if steering:
        out.append(f"## Most steered open issues ({len(steering)})")
        out.append("")
        for s in steering:
            out.append(f"  {s['key']:<10} {s['prompts']:>3} prompts  {s['status']:<11} {s['title']}")
        out.append("")

    out += lint_mod.render(payload.get("knowledge_lint"))
    out += render_ingest(payload.get("knowledge_ingest"))

    wip = payload["wip"]
    if wip["over"]:
        out.append(f"> WIP is {wip['count']}, over the limit of {wip['limit']}.")
        out.append("")

    counts = payload["counts"]
    open_by_status = ", ".join(
        f"{k} {v}" for k, v in counts["by_status"].items()
        if v and k not in ("done", "cancelled")
    )
    out.append("## Counts")
    out.append("")
    out.append(f"  open {counts['open']} — {open_by_status or 'none'}")
    out.append(
        "  priority — "
        + ", ".join(f"{k} {v}" for k, v in counts["open_by_priority"].items() if v)
    )
    deltas = payload.get("deltas")
    if deltas:
        sign = "+" if deltas["open"] >= 0 else ""
        out.append(f"  open change since {payload['previous_date']}: {sign}{deltas['open']}")
    out.append("")
    return "\n".join(out)
