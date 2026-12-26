"""FastAPI REST API routes for stompy-ticketing.

Ticket sub-resources, links and board views. The router is mounted at
/projects/{name}/tickets by the host application.

The HOST owns GET/POST /projects/{name}/tickets (list + create): its handlers
go through the one project-access resolver (shared membership, write-role
gate). The plugin's own pair was mounted AFTER the host's and never ran —
STOMPY-1589 removed it in 0.7.1 rather than keep a dead twin.

The router receives the DB connection via FastAPI dependency injection.
"""

from typing import Annotated, Callable, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from stompy_ticketing.cache_refresh import refresh_ticket_cache
from stompy_ticketing.refs import TICKET_REF_RE, TicketRefError, coerce_ticket_ref
from stompy_ticketing.history import GUARDIAN_ACTOR
from stompy_ticketing.models import (
    BatchCloseRequest,
    TicketWrite,
    BatchMoveRequest,
    BatchOperationResult,
    BoardView,
    ContextLinkCreate,
    SearchResult,
    TicketLinkCreate,
    TicketLinkResponse,
    TicketResponse,
    TicketTransition,
    TicketUpdate,
)
from stompy_ticketing.actors import redact_payload
from stompy_ticketing.service import (
    InvalidTransitionError,
    LinkAlreadyExistsError,
    LinkRefusedError,
    TicketService,
)

async def ticket_write_query(request: Request):
    from stompy_ticketing.ticket_text import REST_WRITE

    token = REST_WRITE.set(True)
    try:
        _check_write_query(request)
        yield
    finally:
        REST_WRITE.reset(token)


def _check_write_query(request: Request):
    """FastAPI otherwise ignores misspelled locations and takes the last repeated key."""
    if request.method not in {"POST", "DELETE", "PUT", "PATCH"}:
        return
    from stompy_ticketing.ticket_text import CLOSE_FIELDS, CONTENT_FIELDS, field_hint, present

    closing = request.url.path.rstrip("/").endswith("/close")
    for key in CONTENT_FIELDS.intersection(request.query_params):
        values = request.query_params.getlist(key)
        if closing and key in CLOSE_FIELDS:
            if len(set(values)) > 1:
                raise HTTPException(422, detail=f"Pass a single {key} value.")
        elif any(present(value) for value in values):
            action = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            hint = field_hint(action, [key])
            raise HTTPException(422, detail=f"Unexpected query field {key}. {hint}")


router = APIRouter(prefix="/projects/{name}/tickets", tags=["Tickets"],
                   dependencies=[Depends(ticket_write_query)])

# Service singleton
_service = TicketService()

# These will be set by the plugin registration to provide DB access.
# get_db_func(project, require_write=...) returns a context manager that
# yields a DB connection. require_write=True asks the HOST to enforce its
# shared-project write-role gate before handing out the connection
# (STOMPY-1423/1432) — reads pass False, mutations True, ALWAYS explicit.
_get_db_for_project: Optional[Callable] = None
_resolve_schema: Optional[Callable] = None
_on_ticket_write: Optional[Callable] = None
_actor_func: Optional[Callable] = None
_history_access: Optional[Callable] = None
_resolve_scoped_prefix: Optional[Callable] = None


def configure_routes(
    get_db_func: Callable,
    resolve_schema_func: Optional[Callable] = None,
    cache_invalidator_func: Optional[Callable] = None,
    actor_func: Optional[Callable] = None,
    history_access_func: Optional[Callable] = None,
    resolve_scoped_prefix_func: Optional[Callable] = None,
) -> None:
    """Configure the router with database access functions.

    Args:
        get_db_func: Function(project, require_write=bool) -> context-manager
            DB connection. require_write=True enforces the host's
            shared-project write-role gate (STOMPY-1423/1432); every call
            site in this module passes it explicitly.
        resolve_scoped_prefix_func: Verify (prefix, addressed project) for this caller.
        resolve_schema_func: Function(name) -> schema name. If None, uses name directly.
        cache_invalidator_func: Optional function(project) called after ticket
            writes to invalidate REST response caches. No-op if None.
        actor_func: Optional function() -> str(internal_id) of the AUTHENTICATED
            caller — the same hook the MCP door stamps (STOMPY-1594). Every
            REST write records it as ticket_history.changed_by; nothing the
            caller sends in a body ever does (STOMPY-2380). None -> NULL.
    """
    global _get_db_for_project, _resolve_schema, _on_ticket_write, _actor_func
    _get_db_for_project = get_db_func
    _resolve_schema = resolve_schema_func
    _on_ticket_write = cache_invalidator_func
    global _history_access, _resolve_scoped_prefix
    _resolve_scoped_prefix = resolve_scoped_prefix_func
    _history_access = history_access_func
    _actor_func = actor_func


def _path_ticket_id(name: str, ticket_id: str) -> int:
    """Resolve before admission. A path segment cannot redirect to a different project."""
    display = TICKET_REF_RE.fullmatch(ticket_id)
    if not display and not (ticket_id.isascii() and ticket_id.isdecimal()):
        raise HTTPException(422, detail="Expected a numeric ticket id or PREFIX-n.")
    try:
        project, number = coerce_ticket_ref(ticket_id, name, scoped=_resolve_scoped_prefix)
    except TicketRefError as exc:
        if display:
            raise HTTPException(404, detail="Ticket not found") from exc
        raise HTTPException(422, detail=str(exc)) from exc
    if project != name:
        raise HTTPException(404, detail="Ticket not found")
    if not number:
        raise HTTPException(422, detail="Expected a positive ticket id.")
    return number


# A synchronous dependency keeps the host's registry lookup off the event loop.
RestTicketId = Annotated[int, Depends(_path_ticket_id)]


def _actor() -> Optional[str]:
    """Who is writing, from the host's identity — never raises into a write."""
    try:
        actor = _actor_func() if _actor_func else None
        return None if actor == GUARDIAN_ACTOR else actor
    except Exception:
        return None


def _link_actor():
    from stompy_ticketing.history import require_actor
    from stompy_ticketing.ticket_audit import AuditRefusal

    try:
        return require_actor(_actor())
    except AuditRefusal as exc:
        raise HTTPException(status_code=exc.status, detail=f"{exc.code}: {exc}") from exc


def _invalidate_ticket_cache(project: str) -> None:
    """Fire-and-forget ticket cache invalidation."""
    refresh_ticket_cache(_on_ticket_write, project, door="rest")


def _get_schema(name: str) -> str:
    """Resolve project name to schema name."""
    return _resolve_schema(name) if _resolve_schema else name


def _require_db():
    """Ensure DB access is configured."""
    if _get_db_for_project is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ticketing plugin DB access not configured",
        )


# --------------------------------------------------------------------------- #
# Ticket CRUD                                                                 #
# --------------------------------------------------------------------------- #


@router.get("/board", response_model=BoardView)
async def board_view(
    name: str,
    view: str = Query("kanban"),
    type: Optional[str] = Query(None),
    ticket_status: Optional[str] = Query(None, alias="status"),
    include_terminal: bool = Query(False),
    include_archived: bool = Query(False),
):
    """Get a kanban or summary board view."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=False) as conn:
        return redact_payload(
            _service.board_view(
                conn, schema,
                type_filter=type,
                view=view,
                status_filter=ticket_status,
                include_terminal=include_terminal,
                include_archived=include_archived,
                fields="card",  # STOMPY-3284: the CLI door reads titles, not bodies
            )
        )


@router.get("/search", response_model=SearchResult)
async def search_tickets(
    name: str,
    query: str = Query(...),
    type: Optional[str] = Query(None),
    ticket_status: Optional[str] = Query(None, alias="status"),
    limit: int = Query(20, ge=1, le=100),
    include_archived: bool = Query(False),
    fields: str = Query("card", pattern="^(card|full)$"),
):
    """Full-text search tickets. Rows are cards (no description body, a
    bounded description_preview) unless fields=full (STOMPY-1923)."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=False) as conn:
        return redact_payload(
            _service.search_tickets(
                conn, schema, query,
                type_filter=type,
                status_filter=ticket_status,
                limit=limit,
                include_archived=include_archived,
                fields=fields,
            )
        )


@router.post("/archive")
async def archive_tickets(name: str, body: Optional[TicketWrite] = None):
    """Manually trigger archival of stale closed tickets."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        count = _service.archive_stale_tickets(conn, schema)
    if count > 0:
        _invalidate_ticket_cache(name)
    return {"status": "archived", "count": count}


# --------------------------------------------------------------------------- #
# Batch Operations                                                             #
# --------------------------------------------------------------------------- #


@router.post("/batch/move", response_model=BatchOperationResult)
async def batch_move(name: str, body: BatchMoveRequest):
    """Move multiple tickets to a target status in one call.

    Two-phase: default is preview (confirm=false), set confirm=true to execute.
    Automatically validates state machine transitions per ticket.
    Max 50 tickets per call.
    """
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        result = _service.batch_transition(
            conn, schema, body.ticket_ids, body.status,
            confirm=body.confirm,
            changed_by=_actor(),
            reason=body.reason or None,
            revisit_by=body.revisit_by or None,
        )
    if body.confirm:
        _invalidate_ticket_cache(name)
    return redact_payload(result)


@router.post("/batch/close", response_model=BatchOperationResult)
async def batch_close(name: str, body: BatchCloseRequest, resolution: Optional[str] = None,
                      reason: Optional[str] = None, note: Optional[str] = None,
                      status: Optional[str] = None):
    """Close multiple tickets in one call.

    Two-phase: default is preview (confirm=false), set confirm=true to execute.
    Closes each ticket directly in its terminal status.
    Max 50 tickets per call.
    """
    from stompy_ticketing.ticket_text import closing_text

    try:
        text = closing_text(body.model_dump(), dict(status=status, resolution=resolution, reason=reason, note=note))
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        result = _service.batch_close(
            conn, schema, body.ticket_ids,
            confirm=body.confirm,
            changed_by=_actor(),
            resolution=text,
        )
    if body.confirm:
        _invalidate_ticket_cache(name)
    return redact_payload(result)


@router.get("/tags")
async def list_tags(
    name: str,
    include_archived: bool = Query(False),
):
    """List all unique tags with usage counts across tickets."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=False) as conn:
        tags = _service.list_tags(conn, schema, include_archived=include_archived)
        return {"tags": tags, "total": len(tags)}


@router.get("/{ticket_id}", response_model=TicketResponse)
async def get_ticket(name: str, ticket_id: RestTicketId):
    """Get a ticket by ID with history and links."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=False) as conn:
        result = _service.get_ticket(conn, schema, ticket_id)
        if not result:
            raise HTTPException(status_code=404, detail=f"Ticket {ticket_id} not found")
        # STOMPY-1991: this door resolves no display names (the host's
        # `display_actors_func` is wired to the MCP door only — giving REST
        # its own attribution is STOMPY-1454's job), so a legacy
        # email-valued actor has nothing to resolve TO. It is still never
        # printed: the placeholder stands until 1454 gives this door names.
        return redact_payload(result)


@router.put("/{ticket_id}", response_model=TicketResponse)
async def update_ticket(name: str, ticket_id: RestTicketId, body: TicketUpdate):
    """Update ticket fields (not status - use /move for that)."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        links = _service.read_links(conn, schema, ticket_id)  # STOMPY-3492: before the write
        try:
            result = _service.update_ticket(conn, schema, ticket_id, body, changed_by=_actor())
        except InvalidTransitionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TicketService.DescriptionWouldReplace as w:
            # STOMPY-2394: the MCP door's refusal; this door opts in with "confirm": true in the body
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "DESCRIPTION_WOULD_REPLACE",
                    "message": (
                        f"update would replace the stored description ({w.stored_length} chars) "
                        "with text that does not contain it, so nothing was written. Send the "
                        'description extended, or "confirm": true in the body to replace it.'
                    ),
                    "stored_length": w.stored_length,
                },
            )
        except TicketService.Conflict as c:
            # STOMPY-2961: same refusal as the MCP action; the caller re-reads and retries
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "CONFLICT",
                    "message": str(c),
                    "expected_updated_at": c.expected_updated_at,
                    "current_updated_at": c.current_updated_at,
                },
            )
        if not result:
            raise HTTPException(status_code=404, detail=f"Ticket {ticket_id} not found")
        result.links, result.context_links = links
    _invalidate_ticket_cache(name)
    return redact_payload(result)


@router.post("/{ticket_id}/move", response_model=TicketResponse)
async def transition_ticket(name: str, ticket_id: RestTicketId, body: TicketTransition):
    """Transition a ticket to a new status to any valid status for its type."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        links = _service.read_links(conn, schema, ticket_id)  # STOMPY-3492: before the write
        try:
            result = _service.transition_ticket(
                conn, schema, ticket_id, body.status,
                reason=body.reason or None, revisit_by=body.revisit_by or None,
                changed_by=_actor(),
            )
            if not result:
                raise HTTPException(
                    status_code=404, detail=f"Ticket {ticket_id} not found"
                )
            result.links, result.context_links = links
        except InvalidTransitionError as e:
            raise HTTPException(status_code=422, detail=str(e))
    if getattr(result, "unchanged", None) is not True:
        _invalidate_ticket_cache(name)
    return redact_payload(result)


# --------------------------------------------------------------------------- #
# Ticket Links                                                                #
# --------------------------------------------------------------------------- #


@router.post("/{ticket_id}/links", response_model=TicketLinkResponse, status_code=status.HTTP_201_CREATED)
async def add_link(name: str, ticket_id: RestTicketId, body: TicketLinkCreate | ContextLinkCreate):
    """Link to one target_id (ticket) or context_label (requires, latest or pinned)."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        try:
            if isinstance(body, ContextLinkCreate):
                link = _service.add_context_link(conn, schema, ticket_id, body, changed_by=_link_actor())
                return redact_payload(TicketLinkResponse.from_context(link))
            return redact_payload(_service.add_link(conn, schema, ticket_id, body, changed_by=_link_actor()))
        except LinkRefusedError as e:
            raise HTTPException(status_code=422, detail=f"{e.code}: {e}")
        except LinkAlreadyExistsError as e:
            suffix = f" (existing link id {e.link_id})" if e.link_id else ""
            raise HTTPException(status_code=409, detail=f"ALREADY_LINKED: {e}{suffix}")


@router.get("/{ticket_id}/links", response_model=List[TicketLinkResponse])
async def list_links(name: str, ticket_id: RestTicketId):
    """List all links for a ticket: ticket links, then context links (kind field)."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=False) as conn:
        return redact_payload(_service.list_all_links(conn, schema, ticket_id))


@router.delete("/{ticket_id}/links/{link_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_link(name: str, ticket_id: RestTicketId, link_id: int, body: Optional[TicketWrite] = None):
    """Remove a ticket link."""
    _require_db()
    schema = _get_schema(name)
    with _get_db_for_project(name, require_write=True) as conn:
        actor = _link_actor()
        # STOMPY-2985: scoped to the path's ticket; an id both tables hold resolves
        # to this ticket's own link. One flat 404 for foreign/unknown link or ticket.
        removed = _service.remove_link(
            conn, schema, link_id, ticket_id=ticket_id, changed_by=actor
        ) or _service.remove_context_link(conn, schema, link_id, ticket_id=ticket_id, changed_by=actor)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Link {link_id} not found")


@router.delete("/{ticket_id}")
def delete_project_ticket(name: str, ticket_id: RestTicketId, confirm: bool = False,
                          body: Optional[TicketWrite] = None,
                          expected_updated_at: Optional[float] = None):
    """Preview removal, or explicitly confirm and retain an owner/admin audit record."""
    from stompy_ticketing.ticket_audit import AuditRefusal, delete_ticket

    _require_db()
    try:
        with _get_db_for_project(name, require_write=True) as conn:
            result = delete_ticket(conn, _get_schema(name), ticket_id, actor=_actor(),
                                   confirm=confirm, expected_updated_at=expected_updated_at)
    except AuditRefusal as exc:
        raise HTTPException(exc.status, detail={"error":exc.code,"message":str(exc)}) from exc
    if confirm:
        _invalidate_ticket_cache(name)
    return result


@router.get("/{ticket_id}/history")
def project_ticket_history(name: str, ticket_id: RestTicketId, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """Owner/admin audit lookup by ID, including deleted tickets."""
    from stompy_ticketing.ticket_audit import AuditRefusal, read_history

    _require_db()
    try:
        with _get_db_for_project(name, require_write=False) as conn:
            return read_history(conn, _get_schema(name), ticket_id, project=name,
                                authorize=_history_access, limit=limit, offset=offset)
    except AuditRefusal as exc:
        raise HTTPException(exc.status, detail={"error":exc.code,"message":str(exc)}) from exc
