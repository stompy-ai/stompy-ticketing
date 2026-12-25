"""The current-row lookup and known-status retry decision for moves."""

from psycopg2 import sql


def read_current(cur, schema, ticket_id):
    cur.execute(
        sql.SQL("SELECT * FROM {}.tickets WHERE id = %s FOR UPDATE").format(sql.Identifier(schema)),
        (ticket_id,),
    )
    return cur.fetchone()


def unchanged_response(service, cur, schema, current, target_status, reason, revisit_by):
    from stompy_ticketing.service import PARKED, _validate_park_args, get_all_statuses

    # Equality alone must not admit unknown legacy status/type strings.
    if current["status"] == target_status and target_status in get_all_statuses(current["type"]):
        if target_status != PARKED or reason is not None or revisit_by is not None:
            _validate_park_args(target_status, reason, revisit_by)
        response = service._row_to_response(current)
        response.history = service._fetch_history(cur, schema, current["id"])
        response.unchanged = True
        response.message = f"already {target_status}"
        return response
    return None


class ClosingTransaction:
    """Let the outer close commit the status and the note together."""

    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def commit(self):
        pass

    def rollback(self):
        pass


def note_present(cur, schema, ticket_id, status, note):
    """Match the exact appended section across UTC days, even after later edits.

    The caller holds the ticket row lock on writes. A preview is advisory.
    History alone cannot prove retention after a description replacement.
    """
    cur.execute(
        sql.SQL("""
            SELECT 1 FROM {s}.ticket_history h JOIN {s}.tickets t ON t.id = h.ticket_id
            WHERE h.ticket_id = %s AND h.field_name = 'description_appended'
              AND split_part(h.new_value, chr(10), 1) ~ %s
              AND substr(h.new_value, strpos(h.new_value, chr(10)) + 1) = %s
              AND strpos(t.description, h.new_value) > 0
            LIMIT 1
        """).format(s=sql.Identifier(schema)),
        (ticket_id, rf"^## Closed as {status} \([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}\)$", note.strip()),
    )
    return cur.fetchone() is not None


def apply_close(service, conn, schema, ticket_id, status, actor, note, *, terminal):
    if not note:
        return service.transition_ticket(conn, schema, ticket_id, status, actor)
    tx = ClosingTransaction(conn)
    try:
        if not terminal:
            service.transition_ticket(tx, schema, ticket_id, status, actor)
        result = service.append_description(tx, schema, ticket_id, note, changed_by=actor)
        if result is None:
            raise RuntimeError("Closing note was not saved")
        conn.commit()
        result.note_kept = True
        return result
    except Exception:
        conn.rollback()
        raise
