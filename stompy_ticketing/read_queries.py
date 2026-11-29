"""Logical archival and NULL-vector matching without persistent maintenance."""

STALE_TTL_SECONDS = 1_209_600


def archive_conditions():
    """One cutoff and terminal set for effective active/archived queries."""
    from stompy_ticketing.service import get_all_terminal_statuses, time

    terminals = get_all_terminal_statuses()
    placeholders = ", ".join(["%s"] * len(terminals))
    stale = (
        "closed_at IS NOT NULL AND closed_at < %s "
        "AND status IN (" + placeholders + ")"
    )
    active = "archived_at IS NULL AND NOT (" + stale + ")"
    archived = "archived_at IS NOT NULL OR (" + stale + ")"
    return active, archived, [time.time() - STALE_TTL_SECONDS] + terminals


def active_tickets():
    active, _, params = archive_conditions()
    return active, params


def projected_archived_at(row):
    """An expired ticket became due at closed_at + TTL, independently of a sweep."""
    stored = row.get("archived_at")
    if stored is not None:
        return stored
    closed = row.get("closed_at")
    if closed is None:
        return None
    from stompy_ticketing.service import get_all_terminal_statuses, time

    if row.get("status") in get_all_terminal_statuses() and closed < time.time() - STALE_TTL_SECONDS:
        return closed + STALE_TTL_SECONDS
    return None


def search_match(tsquery):
    """Indexed full-text rows, or literal terms for a pre-trigger NULL vector."""
    terms = tsquery.split(" | ")
    fragments, params = [], [tsquery]
    for term in terms:
        escaped = term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        fragments.append("(title ILIKE %s OR description ILIKE %s)")
        params.extend(["%" + escaped + "%"] * 2)
    condition = (
        "(content_tsvector @@ to_tsquery('english', %s) OR "
        "(content_tsvector IS NULL AND (" + " OR ".join(fragments) + ")))"
    )
    return condition, params
