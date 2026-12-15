"""Throttled legacy maintenance after a successful ticket write, never a read."""

from functools import wraps


def maintain(service, conn, schema):
    from stompy_ticketing.service import run_if_due, sweep_if_due

    sweep_if_due(service, conn, schema)
    run_if_due(
        "tsvector_backfill", conn, schema,
        lambda: service._backfill_null_tsvectors(conn, schema) >= service.TSVECTOR_BACKFILL_LIMIT,
    )


def after_ticket_write(fn):
    """Preserve signatures and propagate failures before scheduling any work."""
    @wraps(fn)
    def wrapped(service, conn, schema, *args, **kwargs):
        result = fn(service, conn, schema, *args, **kwargs)
        from stompy_ticketing.ticket_transition import ClosingTransaction
        if result is not None and not isinstance(conn, ClosingTransaction):
            if getattr(result, "unchanged", None) is not True:
                maintain(service, conn, schema)
        return result

    return wrapped
