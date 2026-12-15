"""Append project-local history on the mutation cursor. The caller owns the transaction."""

import json
import time

from psycopg2 import sql

from stompy_ticketing.ticket_audit import AuditRefusal


GUARDIAN_ACTOR = "ivory-guardian"


def require_actor(actor):
    if not str(actor).isascii() or not str(actor).isdigit() or int(actor) <= 0:
        raise AuditRefusal(403, "ACTOR_REQUIRED", "An authenticated actor is required")
    return str(actor)


def record_change(cur, schema, ticket_id, field, before, after, actor, at):
    cur.execute(
        sql.SQL("""
            INSERT INTO {}.ticket_history
                (ticket_id, field_name, old_value, new_value, changed_by, changed_at)
            VALUES (%s, %s, %s, %s, %s, %s)
        """).format(sql.Identifier(schema)),
        (ticket_id, field, before, after, actor, at),
    )


def lock_tickets(cur, schema, *ids):
    cur.execute(
        sql.SQL("SELECT id FROM {}.tickets WHERE id=ANY(%s) ORDER BY id FOR UPDATE").format(
            sql.Identifier(schema)
        ),
        (list(ids),),
    )


def record_edge(cur, schema, row, actor, *, removed=False):
    context = "context_label" in row
    if context:
        ids = [row["ticket_id"]]
        keys = ("context_label", "context_version")
    else:
        ids = sorted({row["source_id"], row["target_id"]})
        keys = ("source_id", "target_id")
    edge = json.dumps({k: row[k] for k in ("id", "link_type", *keys)})
    field = "context_link" if context else "ticket_link"
    at = time.time() if removed else row["created_at"]
    for tid in ids:
        record_change(
            cur, schema, tid, field, edge if removed else None, None if removed else edge, actor, at
        )


def unlink(conn, schema, link_id, ticket_id, actor, *, context):
    actor = require_actor(actor)
    ns = sql.Identifier(schema)
    table = sql.Identifier("ticket_context_links" if context else "ticket_links")
    endpoint = sql.SQL("ticket_id") if context else sql.SQL("source_id,target_id")
    match = sql.SQL("ticket_id = %s" if context else "source_id = %s OR target_id = %s")
    where = sql.SQL("id = %s AND (%s::int IS NULL OR {})").format(match)
    params = (
        (link_id, ticket_id, ticket_id) if context else (link_id, ticket_id, ticket_id, ticket_id)
    )
    cur = conn.cursor()
    try:
        # Match deletion's parent-before-edge lock order. Recheck scope under the delete lock.
        cur.execute(
            sql.SQL("""
            SELECT id FROM {}.tickets WHERE id IN (
                SELECT unnest(ARRAY[{}]) FROM {}.{} WHERE {}
            ) ORDER BY id FOR UPDATE
        """).format(ns, endpoint, ns, table, where),
            params,
        )
        cur.execute(
            sql.SQL("DELETE FROM {}.{} WHERE {} RETURNING *").format(ns, table, where), params
        )
        row = cur.fetchone()
        if row:
            record_edge(cur, schema, row, actor, removed=True)
        conn.commit()
        return row is not None
    except Exception:
        conn.rollback()
        raise
