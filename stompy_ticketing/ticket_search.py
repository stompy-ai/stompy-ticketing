"""Ticket search without archive or search-vector maintenance writes."""

from psycopg2 import sql
from stompy_ticketing.models import SearchResult
from stompy_ticketing.read_queries import active_tickets, search_match


def search_tickets(
    service, conn, schema, query, type_filter=None, status_filter=None,
    limit=20, include_archived=False, fields="card",
):
    """Full-text search tickets using tsvector with OR-based ranking.

    Rows are CARDS unless fields="full" (STOMPY-1923): no description
    body, a bounded description_preview instead.

    Uses OR logic between query terms so that partial matches are returned,
    ranked by ts_rank (documents matching more terms rank higher).
    Stemming is applied via the 'english' text search configuration.

    Args:
        conn: Database connection.
        schema: PostgreSQL schema name.
        query: Search query string.
        type_filter: Filter by type.
        status_filter: Filter by status.
        limit: Max results.
        include_archived: Include archived tickets (default False).

    Returns:
        Search results ranked by relevance.
    """
    cur = conn.cursor()
    tsquery_param = service._build_or_tsquery_param(query)

    use_fulltext = bool(tsquery_param)

    where_clauses = []
    params = []

    if use_fulltext:
        match, match_params = search_match(tsquery_param)
        where_clauses.append(match)
        params.extend(match_params)

    if not include_archived:
        active, active_params = active_tickets()
        where_clauses.append(active)
        params.extend(active_params)

    if type_filter:
        where_clauses.append("type = %s")
        params.append(type_filter)

    if status_filter:
        where_clauses.append("status = %s")
        params.append(status_filter)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    if use_fulltext:
        cur.execute(
            sql.SQL("""
                SELECT *, ts_rank(
                    COALESCE(content_tsvector, to_tsvector('english',
                        coalesce(title, '') || ' ' || coalesce(description, ''))),
                    to_tsquery('english', %s)
                ) as rank
            FROM {}.tickets
            {}
                ORDER BY rank DESC, updated_at DESC, id DESC
            LIMIT %s
            """).format(sql.Identifier(schema), sql.SQL(where_sql)),
            [tsquery_param] + params + [limit],
        )
    else:
        cur.execute(
            sql.SQL("""
            SELECT *
            FROM {}.tickets
            {}
                ORDER BY updated_at DESC, id DESC
            LIMIT %s
            """).format(sql.Identifier(schema), sql.SQL(where_sql)),
            params + [limit],
        )
    rows = cur.fetchall()
    tickets = [service._row_to_response(r) for r in rows]
    if fields != "full":
        tickets = [service.to_card(t) for t in tickets]
    return SearchResult(
        tickets=tickets,
        total=len(rows),
        query=query,
        include_archived=include_archived,
    )
