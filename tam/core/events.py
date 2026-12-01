"""Audit log writer and reader.

Every mutating call in core funnels through `record`. `issue_key` is
denormalised alongside `issue_id` on purpose: when an issue is deleted its
history must remain readable, and a dangling id is not readable.
"""

from ..clock import utcnow
from ..models import Event


def record(conn, *, issue_id, issue_key, actor, kind,
           field=None, old=None, new=None, note=None, at=None):
    conn.execute(
        "INSERT INTO event(issue_id, issue_key, actor, kind, field, old_value,"
        " new_value, note, at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            issue_id,
            issue_key,
            actor,
            kind,
            field,
            None if old is None else str(old),
            None if new is None else str(new),
            note,
            at or utcnow(),
        ),
    )


def history(conn, issue_key, limit=200):
    rows = conn.execute(
        "SELECT * FROM event WHERE issue_key=? ORDER BY at ASC, id ASC LIMIT ?",
        (issue_key, limit),
    ).fetchall()
    return [Event.from_row(r) for r in rows]


def recent(conn, since, limit=500, until=None, before=None):
    """Events at or after `since` (and before `until`), newest first.

    `limit` keeps the newest rows, so a window holding more than `limit` events
    silently loses its oldest ones. Page backwards by passing the smallest `id`
    received as `before`; `until` bounds a time window but cannot page, since
    many events share one second.
    """
    sql, params = "SELECT * FROM event WHERE at >= ?", [since]
    if until:
        sql += " AND at < ?"
        params.append(until)
    if before is not None:
        sql += " AND id < ?"
        params.append(int(before))
    rows = conn.execute(sql + " ORDER BY at DESC, id DESC LIMIT ?",
                        params + [limit]).fetchall()
    return [Event.from_row(r) for r in rows]
