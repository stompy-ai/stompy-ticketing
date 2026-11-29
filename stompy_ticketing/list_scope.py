"""Explicit, bounded list scope; the host owns discovery, access and shaping."""

from typing import Annotated, Any, Callable, Optional

from pydantic import WrapValidator

from stompy_ticketing.errors import mcp_error
from stompy_ticketing.models import Priority, TicketListFilters, TicketType
from stompy_ticketing.response_encoding import toon_encode
from stompy_ticketing.search_scope import MAX_OFFSET, scope_refusal


def _page_integer(value, handler):
    # Keep booleans visible to the aggregate validator instead of the SDK's
    # usual True -> 1 coercion. Legacy singular bounds still use their old body.
    return value if isinstance(value, bool) else handler(value)


PageInteger = Annotated[int, WrapValidator(_page_integer)]


def legacy_list(service, conn, schema, *, type_filter, status_filter, priority_filter,
                assignee, tags, grep, limit, offset, include_archived, fields):
    """Extracted unchanged singular filters/bounds; no discovery or new I/O."""
    effective_limit = min(limit, 200) if limit is not None else 20
    effective_offset = offset if offset is not None else 0
    filters = TicketListFilters(
        type=TicketType(type_filter) if type_filter else None,
        status=status_filter,
        priority=Priority(priority_filter) if priority_filter else None,
        assignee=assignee,
        tags=tags,
        grep=grep,
        limit=effective_limit,
        offset=effective_offset,
        include_archived=include_archived,
    )
    return service.list_tickets(conn, schema, filters, fields=fields or "card")


def list_scope_answer(
    callback: Optional[Callable[..., Optional[dict[str, Any]]]], action: str, *,
    project=None, projects=None, per_project_limit=None, project_offset=None,
    limit=None, offset=None, type_filter=None, status_filter=None, priority_filter=None,
    assignee=None, tags=None, grep=None, include_archived=False, fields=None,
) -> Optional[str]:
    """None delegates only unchanged legacy calls, never an aggregate decline."""
    scoped = projects is not None or project == "*" or per_project_limit is not None or project_offset is not None
    if not scoped:
        return None
    if action != "list":
        return mcp_error("INVALID_ARGUMENT", "Aggregate scope is supported only for action='list'.")
    if projects is None and project != "*":
        return mcp_error("INVALID_ARGUMENT", "List aggregation requires explicit projects or project='*'.")
    limit = 20 if limit is None else limit
    offset = 0 if offset is None else offset
    per_project_limit = 20 if per_project_limit is None else per_project_limit
    project_offset = 0 if project_offset is None else project_offset
    refusal = scope_refusal(project, projects, limit, per_project_limit, project_offset)
    if refusal is not None:
        return mcp_error("INVALID_ARGUMENT", refusal)
    if projects is not None and "*" in projects:
        return mcp_error("INVALID_ARGUMENT", "Use project='*'; projects must contain names, not '*'.")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= MAX_OFFSET:
        return mcp_error("INVALID_ARGUMENT", f"offset must be between 0 and {MAX_OFFSET}.")
    if fields not in (None, "card", "full"):
        return mcp_error("INVALID_ARGUMENT", "fields must be card or full.")
    filters = TicketListFilters(
        type=TicketType(type_filter) if type_filter else None,
        status=status_filter,
        priority=Priority(priority_filter) if priority_filter else None,
        assignee=assignee, tags=tags, grep=grep, limit=limit, offset=offset,
        include_archived=include_archived,
    )
    if callback is None:
        return mcp_error("LIST_FAILED", "This host does not support multi-project lists; no session fallback.")
    payload = callback(
        project=project, projects=projects,
        type_filter=filters.type.value if filters.type else None,
        status_filter=filters.status,
        priority_filter=filters.priority.value if filters.priority else None,
        assignee=filters.assignee, tags=filters.tags, grep=filters.grep,
        limit=limit, offset=offset, per_project_limit=per_project_limit,
        project_offset=project_offset, include_archived=filters.include_archived,
        fields=fields or "card",
    )
    if payload is None:
        return mcp_error("LIST_FAILED", "The host declined this list scope; no session fallback was used.")
    # Already addressed per group. A singular presenter would erase empty
    # groups/counts or overwrite different projects' prefixes and URLs.
    return toon_encode(payload)
