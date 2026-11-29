"""The current-row lookup and known-status retry decision for moves."""

from psycopg2 import sql


def read_current(cur, schema, ticket_id):
    cur.execute(
        sql.SQL("SELECT * FROM {}.tickets WHERE id = %s").format(sql.Identifier(schema)),
        (ticket_id,),
    )
    return cur.fetchone()


def unchanged_response(service, cur, schema, current, target_status):
    from stompy_ticketing.service import get_all_statuses

    # Equality alone must not admit unknown legacy status/type strings.
    if current["status"] == target_status and target_status in get_all_statuses(current["type"]):
        response = service._row_to_response(current)
        response.history = service._fetch_history(cur, schema, current["id"])
        response.unchanged = True
        response.message = f"already {target_status}"
        return response
    return None
