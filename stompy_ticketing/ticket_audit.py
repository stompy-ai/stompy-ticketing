"""Project-local ticket snapshots. The host owns schema rollout and role resolution."""

import time

from psycopg2 import sql
from psycopg2.extras import Json

from stompy_ticketing.actors import safe_actor


class AuditRefusal(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def _missing():
    raise AuditRefusal(404, "TICKET_NOT_FOUND", "Ticket not found")


def _snapshot(cur, ns, ticket_id, *, locked):
    """Lock parent first so FK checks serialize additions. Lock edges against removal."""
    lock = sql.SQL(" FOR UPDATE") if locked else sql.SQL("")
    cur.execute(
        sql.SQL("SELECT to_jsonb(t) AS data FROM {}.tickets t WHERE id=%s{}").format(ns, lock),
        (ticket_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    snapshot = {"version": 1, "ticket": row["data"]}
    for key, table in (
        ("links", "ticket_links"),
        ("context_links", "ticket_context_links"),
        ("history", "ticket_history"),
    ):
        if key == "links":
            condition = sql.SQL("source_id=%s OR target_id=%s")
            params = (ticket_id, ticket_id)
        else:
            condition = sql.SQL("ticket_id=%s")
            params = (ticket_id,)
        cur.execute(
            sql.SQL("SELECT to_jsonb(t) AS data FROM {}.{} t WHERE {} ORDER BY id{}").format(
                ns, sql.Identifier(table), condition, lock
            ),
            params,
        )
        snapshot[key] = [row["data"] for row in cur.fetchall()]
    return snapshot


def delete_ticket(conn, schema, ticket_id, *, actor, confirm=False, expected_updated_at=None):
    if not ticket_id:
        raise AuditRefusal(422, "TICKET_ID_REQUIRED", "Supply ticket_id to delete one ticket")
    if not actor:
        raise AuditRefusal(403, "ACTOR_REQUIRED", "An authenticated actor is required")
    if getattr(conn, "autocommit", False) is True:
        raise RuntimeError("Ticket deletion requires a transaction")
    ns = sql.Identifier(schema)
    try:
        with conn.cursor() as cur:
            snap = _snapshot(cur, ns, ticket_id, locked=confirm)
            if not snap:
                _missing()
            row = snap["ticket"]
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise AuditRefusal(
                    409, "CONFLICT", "Ticket changed. Read it again before deleting."
                )
            now = time.time()
            if not confirm:
                return {
                    "action": "preview",
                    "ticket_id": ticket_id,
                    "title": row["title"],
                    "updated_at": row["updated_at"],
                    "links": len(snap["links"]),
                    "context_links": len(snap["context_links"]),
                    "active_lease": (row.get("claimed_until") or 0) > now,
                    "message": "Confirm to delete the ticket, end its lease and remove its links. "
                    "The owner and project admins retain an audit snapshot.",
                }
            cur.execute(
                sql.SQL(
                    "INSERT INTO {}.ticket_deletions "
                    "(ticket_id,deleted_by,deleted_at,from_status,snapshot) "
                    "VALUES (%s,%s,%s,%s,%s)"
                ).format(ns),
                (ticket_id, actor, now, row["status"], Json(snap)),
            )
            cur.execute(
                sql.SQL("DELETE FROM {}.tickets WHERE id=%s RETURNING id").format(ns), (ticket_id,)
            )
            if not cur.fetchone():
                raise RuntimeError("Ticket deletion was not applied")
        conn.commit()
        return {"action": "deleted", "ticket_id": ticket_id, "deleted_at": now}
    except Exception:
        conn.rollback()
        raise


def read_history(conn, schema, ticket_id, *, project, authorize, limit=None, offset=0):
    if authorize is None or authorize(project, schema, conn) is not True:
        raise AuditRefusal(
            403, "HISTORY_FORBIDDEN", "Only the owner or a project admin can read the audit log"
        )
    if not ticket_id:
        raise AuditRefusal(422, "TICKET_ID_REQUIRED", "Supply ticket_id for history")
    if limit is None:
        limit = 50
    if not (1 <= limit <= 200 and offset >= 0):
        raise AuditRefusal(422, "INVALID_ARGUMENT", "Use limit 1–200 and a nonnegative offset")
    ns = sql.Identifier(schema)
    with conn.cursor() as cur:
        # A concurrent deletion wins over an incomplete live read.
        snap = _snapshot(cur, ns, ticket_id, locked=False)
        cur.execute(
            sql.SQL(
                "SELECT deleted_by,deleted_at,from_status,snapshot "
                "FROM {}.ticket_deletions WHERE ticket_id=%s"
            ).format(ns),
            (ticket_id,),
        )
        deletion = cur.fetchone()
    out = {"action": "history", "ticket_id": ticket_id, "deleted": bool(deletion)}
    if deletion:
        snap = deletion["snapshot"]
        out.update(
            deleted_by=safe_actor(deletion["deleted_by"]),
            deleted_at=deletion["deleted_at"],
            from_status=deletion["from_status"],
            to_status=None,
        )
    if not snap:
        _missing()
    ticket = dict(snap["ticket"])
    for private in ("content_tsvector", "claimed_by", "claimed_at", "claimed_until", "content_hash"):
        ticket.pop(private, None)
    ticket["created_by"] = safe_actor(ticket.get("created_by"))
    out.update(ticket=ticket, version=snap["version"], offset=offset)
    for key in ("history", "links", "context_links"):
        rows = snap[key]
        out[key + "_count"] = len(rows)
        out[key] = rows[offset : offset + limit]
        if len(rows) > offset + limit:
            out["next_offset"] = offset + limit
    for change in out["history"]:
        change["changed_by"] = safe_actor(change.get("changed_by"))
    return out
