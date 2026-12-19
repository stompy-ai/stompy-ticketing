"""STOMPY-2123: require a retained reference, without network lookups."""

import re

from psycopg2 import sql

from stompy_ticketing.errors import InvalidTransitionError
from stompy_ticketing.models import BatchItemResult, BatchOperationResult

POSITIVE = {"resolved", "done", "shipped"}
GUIDANCE = (
    "Resolving a bug requires merge evidence. Use close or batch_close with a "
    "resolution naming a commit SHA, PR number or URL, or no_code_change: <reason>."
)

# A ticket number (STOMPY-123), a release version or a date alone is not a PR.
_PR = re.compile(
    r"(?<![\w#])(?:#|(?:PR|pull request)\s*#?\s*)[1-9][0-9]*\b"
    r"|https?://[^\s/]+/[^\s]+/pull/[1-9][0-9]*\b", re.I
)
_SHA = re.compile(r"\b(?:(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}|[0-9]{40}|(?:sha|commit)[: ]+[0-9]{7,39})\b", re.I)
_NO_CODE = re.compile(r"\bno_code_change\b[\s:=\-]+(.+)", re.I | re.S)
_REFERENCE = re.compile(r"\b[A-Z][A-Z0-9_]*-[1-9][0-9]*\b|https?://\S+", re.I)


def has_evidence(note):
    if not note:
        return False
    if _PR.search(note) or _SHA.search(note):
        return True
    marker = _NO_CODE.search(note)
    if not marker:
        return False
    reason = marker.group(1).strip()
    if re.match(r"fixed[ _-]+elsewhere\b", reason, re.I):
        return bool(_REFERENCE.search(reason))
    return any(c.isalpha() for c in reason)


def require_evidence(kind, target, note):
    if kind == "bug" and target in POSITIVE and not has_evidence(note):
        raise InvalidTransitionError(GUIDANCE)


def preflight(conn, schema, ids, confirm, *, target=None, resolution=None, terminals=()):
    """Refuse the entire request before the first per-item commit.

    Moves cannot carry closing notes. Closing an already terminal ticket and
    moving to the same status are read-only retries. Other validation errors
    retain the normal per-item contract.
    """
    closing = target is None
    if closing:
        if (resolution or "").strip().lower() in {"wont_fix", "cancelled", "rejected", "deferred", "decided"}:
            return None
        if has_evidence(resolution):
            return None
    elif target not in POSITIVE:
        return None

    cur = conn.cursor()
    cur.execute(
        sql.SQL("SELECT id, type, status FROM {}.tickets WHERE id = ANY(%s) ORDER BY id"
                + (" FOR UPDATE" if confirm else "")).format(sql.Identifier(schema)),
        (list(ids),),
    )
    blocked = [
        str(row["id"]) for row in cur.fetchall()
        if row["type"] == "bug"
        and (row["status"] not in terminals if closing else row["status"] != target)
    ]
    if not blocked:
        return None

    message = f"Batch refused for bug IDs {', '.join(blocked)}. {GUIDANCE}"
    return BatchOperationResult(
        action="batch_close" if closing else "batch_move", total=len(ids),
        succeeded=0, failed=len(ids), dry_run=not confirm,
        results=[BatchItemResult(ticket_id=tid, success=False, error=message) for tid in ids],
    )
