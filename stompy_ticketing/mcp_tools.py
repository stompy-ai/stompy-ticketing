"""MCP tool definitions for stompy-ticketing.

Provides five tools, separating read-only access from ticket mutations:
- ticket: Primary CRUD + transitions
- ticket_read: Read-only get/list/list_tags using the same handlers
- ticket_link: Relationship management
- ticket_board: Dashboard view
- ticket_search: Full-text search

Registration pattern: register_ticketing_tools() takes the FastMCP instance
and helper functions from the host (Stompy), decoupling this plugin from
Stompy internals.
"""

import json
from functools import partial
import time as _time

from stompy_ticketing.cache_refresh import refresh_ticket_cache
from stompy_ticketing.history import GUARDIAN_ACTOR
from stompy_ticketing.ticket_audit import AuditRefusal, delete_ticket, read_history
from typing import Annotated, Any, Callable, List, Literal, Optional, Union

from pydantic import Field, WithJsonSchema

from stompy_ticketing.arg_types import IdsArg, TagsArg  # STOMPY-3814
from stompy_ticketing import duplicates
from stompy_ticketing.move_answer import move_answer
from stompy_ticketing.db_error_answer import caught_error_answer, is_statement_cancel
from stompy_ticketing.errors import mcp_error, not_found_error, recoverable_error
from stompy_ticketing.leases import LeaseRefused
from stompy_ticketing.archival import ArchiveRefused
from stompy_ticketing.archive_actions import archive_action
from stompy_ticketing.refs import TicketRefError, coerce_ticket_ref as coerce_ref, same_project
from stompy_ticketing.ticket_projection import card_with_size as _card_with_size, get_view, status_change as _status_change
from stompy_ticketing.ticket_answers import verified_creator
from stompy_ticketing.ticket_display import _display_prefix, _url_project, display_answer
from stompy_ticketing.read_tools import register_ticket_read
from stompy_ticketing.tool_annotations import READ_ONLY as _DEFAULT_READ_ONLY, WRITE as _DEFAULT_WRITE
from stompy_ticketing.safe_regex import compile_search_regex
from stompy_ticketing.response_encoding import _omit_empty, toon_encode as _toon_encode
from stompy_ticketing.search_scope import needs_scope_host, shared_search
from stompy_ticketing.list_scope import PageInteger, legacy_list, list_scope_answer
from stompy_ticketing.tool_actions import (
    TICKET_WRITE_ACTIONS, TICKET_READ_ACTIONS, TICKET_LINK_WRITE_ACTIONS, TICKET_LINK_READ_ACTIONS,
)

from psycopg2 import OperationalError as _OperationalError

from stompy_ticketing.models import (
    MAX_GREP_LENGTH,
    ContextLinkCreate,
    ContextLinkType,
    LinkType,
    ticket_link_type_message,
    Priority,
    TicketCreate,
    TicketLinkCreate,
    TicketType,
    TicketUpdate,
)
from stompy_ticketing.actors import redact_actors
from stompy_ticketing.service import (
    InvalidTransitionError,
    ParkArgumentError,
    LinkAlreadyExistsError,
    LinkRefusedError,
    TicketService,
)


# Addresses a whole payload: (payload, project) -> payload, mutated in place.
# INJECTED BY THE HOST at registration (src/services/object_urls.stamp_urls),
# so BOTH the URL grammar and the shape rule — a per-object `url`, but ONE
# `url_template` on a list of cards (STOMPY-1925) — have exactly one
# implementation, shared with the REST door (STOMPY-1927). A host that predates
# 1929 injects nothing and payloads are unchanged.
_stamp_urls_func: Optional[Callable] = None


def _bind_display(project_name, prefix):
    """Bind the display prefix and project for ONE tool call. Returns the token
    pair to hand back to ``_unbind_display`` in the caller's finally block."""
    return (_display_prefix.set(prefix), _url_project.set(project_name))


def _unbind_display(token) -> None:
    prefix_token, project_token = token
    _display_prefix.reset(prefix_token)
    _url_project.reset(project_token)


def _stamp_urls(data: Any) -> Any:
    """Hand the payload to the host's stamper. Never raises into a response."""
    project = _url_project.get()
    if not _stamp_urls_func or not project:
        return data
    try:
        return _stamp_urls_func(data, project)
    except Exception:
        return data


def _safe_json(data: Any, *, creator: Optional[str] = None) -> str:
    """Serialize data as TOON for token-efficient MCP responses.

    When the request-scoped ``_display_prefix`` contextvar is set (each tool
    sets it after project resolution and resets it in ``finally``),
    ticket-shaped dicts gain ``display_id``. Outside a tool call the var is
    unset and output is undecorated — display_id is a presentation concern
    of the MCP layer, not part of the service-level ticket contract.
    """
    try:
        data = display_answer(data, creator)
        data = _stamp_urls(data)
        return _toon_encode(_omit_empty(data))
    except Exception as e:
        return mcp_error('RESPONSE_ENCODING_FAILED', str(e))


def register_ticketing_tools(
    mcp_instance: Any,
    get_db_func: Callable,
    check_project_func: Callable,
    get_project_func: Callable,
    resolve_schema_func: Optional[Callable] = None,
    notify_resolution_func: Optional[Callable] = None,
    resolve_prefix_func: Optional[Callable] = None,
    get_prefix_func: Optional[Callable] = None,
    actor_func: Optional[Callable] = None,
    display_actors_func: Optional[Callable] = None,
    stamp_urls_func: Optional[Callable] = None,
    read_only_annotations: Optional[Any] = None,
    write_annotations: Optional[Any] = None,
    search_tickets_func: Optional[Callable] = None,
    list_tickets_func: Optional[Callable] = None,
    history_access_func: Optional[Callable] = None,
    destructive_annotations: Optional[Any] = None,
    cache_invalidator_func: Optional[Callable] = None,
    personal_actor_func: Optional[Callable] = None,
    resolve_scoped_prefix_func: Optional[Callable] = None,
    resolve_url_project_func: Optional[Callable] = None,
) -> None:
    """Register ticketing MCP tools on the given FastMCP instance.

    actor_func() -> Optional[str]: the caller's identity as str(internal_id)
    (STOMPY-1594) — written as tickets.created_by on create and as
    ticket_history.changed_by on every write. display_actors_func(ids) ->
    {id: display} resolves those ids for the reader (ticket get). Both
    optional: an older host leaves the columns NULL, as before.

    Args:
        mcp_instance: FastMCP server to register tools on.
        get_db_func: Function(project=None, require_write=bool) ->
            context-manager DB connection. require_write=True enforces the
            host's shared-project write-role gate (STOMPY-1423/1432):
            viewers of a shared project are refused mutating acquisitions.
            Every call site passes it explicitly, derived from the action.
        check_project_func: Function(project=None) -> error string or None.
        get_project_func: Function(project=None) -> project name string.
        resolve_schema_func: Optional function(name) -> schema name. If None,
            uses the project name directly as the schema.
        notify_resolution_func: Optional callback(report, new_status) for bug
            resolution emails on mcp_global tickets.
        stamp_urls_func: Optional function(payload, project) -> payload that
            adds each object's canonical url, or one url_template to a list of
            cards (STOMPY-1929/1925). The host owns both the grammar and the
            shape rule; omitting it leaves payloads unchanged.
    """
    global _stamp_urls_func
    if stamp_urls_func is not None:
        _stamp_urls_func = stamp_urls_func

    service = TicketService()
    READ_ONLY = _DEFAULT_READ_ONLY if read_only_annotations is None else read_only_annotations
    WRITE = _DEFAULT_WRITE if write_annotations is None else write_annotations

    def _actor() -> Optional[str]:
        """Who is writing (STOMPY-1594) — never raises into a write."""
        try:
            actor = actor_func() if actor_func else None
            # Never forward the direct service writer through an MCP identity hook.
            return None if actor == GUARDIAN_ACTOR else actor
        except Exception:
            return None

    def _decorate(ticket):
        """Fill created_by_display / changed_by_display for the reader — and
        never let an ADDRESS ride the raw field (STOMPY-1991).

        `changed_by` holds an identity (STOMPY-1594), but rows written before
        the host stopped stamping emails hold a literal address, and this
        payload is readable by every member of a shared project. Filling only
        the `*_display` fields left those addresses on the wire on both doors,
        because the host's resolver omits ids it cannot name. So an actor
        value that CONTAINS an `@` is replaced by what the host is willing to
        show this reader, and by "a member" when the host will show nothing —
        never by the address itself.

        The host owns the rule (its `attribution_display`: display name, else
        handle, else the reader's OWN address, else nothing); this only
        refuses to print what the host withheld. A numeric id is untouched:
        it names nobody by itself and callers still key on it.
        """
        ids = {ticket.created_by} | {h.changed_by for h in getattr(ticket, "history", [])}
        ids.discard(None)
        if not ids or not display_actors_func:
            return redact_actors(ticket, {})
        try:
            names = display_actors_func(sorted(ids)) or {}
        except Exception:
            return redact_actors(ticket, {})
        if ticket.created_by:
            ticket.created_by_display = names.get(ticket.created_by)
        for h in getattr(ticket, "history", []):
            if h.changed_by:
                h.changed_by_display = names.get(h.changed_by)
        # ORDER, and it is deliberate: the display fields are keyed off the
        # PRE-redaction value, because that value is what the host was asked
        # about. Redaction runs last, so the raw field can never carry an
        # address the display field already replaced (Kimi review of #35).
        return redact_actors(ticket, names)

    def _get_schema(project_name: str) -> str:
        """Resolve project name to PostgreSQL schema name."""
        return resolve_schema_func(project_name) if resolve_schema_func else project_name

    coerce_ticket_ref = partial(
        coerce_ref, scoped=resolve_scoped_prefix_func, address=resolve_url_project_func
    )

    def _same_project(ref_project, project):
        # Scoped resolvers return the checked address itself. Only legacy
        # callbacks need the schema fallback for renamed projects (3912).
        if resolve_scoped_prefix_func is not None:
            return ref_project == project
        return same_project(ref_project, project, resolve_schema_func)

    destructive = destructive_annotations if destructive_annotations is not None else {
        "readOnlyHint": False, "destructiveHint": True,
    }

    @mcp_instance.tool(title="Manage Tickets", annotations=destructive)
    async def ticket(
        action: Literal['create', 'get', 'update', 'append', 'move', 'list', 'list_tags', 'close', 'archive', 'batch_archive', 'unarchive', 'batch_move', 'batch_close', 'claim', 'release', 'claim_next', 'delete', 'history'],
        title: Optional[str] = None,
        description: Optional[str] = None,
        type: Annotated[Optional[Literal['task', 'bug', 'feature', 'decision']], Field(description='create: defaults to task when omitted.')] = None,
        priority: Annotated[Optional[Literal['urgent', 'high', 'medium', 'low', 'none']], Field(description='create: defaults to medium when omitted.')] = None,
        status: Annotated[Optional[str], Field(description='Target status for move/batch_move; status filter for list.')] = None,
        assignee: Optional[str] = None,
        tags: Annotated[Optional[TagsArg], Field(description='A list of tags or a comma-separated string.')] = None,
        ticket_id: Annotated[Optional[Union[int, str]], Field(description='Numeric ID, prefixed ID (PREFIX-123), or full ticket URL.')] = None,
        ticket_ids: Annotated[Optional[IdsArg], Field(description='Batch IDs as a list or comma-separated string; numeric, prefixed or ticket URLs, all from one project.')] = None,
        confirm: Annotated[bool, Field(description='Execute delete or batch preview. On update, allow body replacement.')] = False,
        resolution: Annotated[Optional[str], Field(description='Only close/batch_close. Task done|cancelled, bug resolved|wont_fix, feature shipped|rejected, decision decided|deferred. Omit for first status. Free text closes with first status and saves a note.')] = None,
        limit: Annotated[Optional[PageInteger], Field(description='history: default 50, max 200; list: default 20, max 200; aggregate lists: 1-100 total tickets.')] = None,
        offset: Annotated[Optional[PageInteger], Field(description='Rows to skip in list or history. Default 0.')] = None,
        include_archived: bool = False,
        project: Optional[str] = None,
        grep: Annotated[Optional[str], Field(description="Filter list titles by fnmatch glob (e.g. 'auth*'); max 200 characters.")] = None,
        expected_updated_at: Annotated[Optional[float], Field(description='Update or delete only if updated_at still matches. Stale values return CONFLICT.')] = None,
        reason: Annotated[Optional[str], Field(description="Required when moving to status='parked'; why work is deferred.")] = None,
        revisit_by: Annotated[Optional[str], Field(description='parked only: optional review date in YYYY-MM-DD format.')] = None,
        fields: Annotated[Optional[Literal['card', 'full']], Field(description='list defaults to card previews; full includes bodies. get defaults to full; card excludes the body and adds description_chars.')] = None,
        agent_label: Annotated[str, Field(description='Caller-supplied lease label, not account identity; max 80 characters.')] = "",
        ttl_minutes: Annotated[int, Field(description='claim/claim_next: 1-480 minutes; default 60.')] = 60,
        dry_run: Annotated[bool, Field(description='create: return possible duplicates without creating a ticket.')] = False,
        projects: Annotated[Optional[List[str]], Field(description='list only: 1-20 explicit project names/addresses; cannot combine with project.')] = None,
        per_project_limit: Annotated[Optional[PageInteger], Field(description='Aggregate list: 1-100 rows per project; default 20.')] = None,
        project_offset: Annotated[Optional[PageInteger], Field(description="With project='*': discovery offset; omit for the first project page.")] = None,
    ) -> str:
        """Manage tickets. Use ticket_read for get/list/list_tags without write approval. Read actions remain compatible here. Pass project= on every call.

        Payloads: list returns CARDS (no description body; description_preview instead) — get returns the FULL record (fields='card' for the card plus description_chars); append returns a receipt (card + appended_chars, description_chars); move/close return the status change only.

        List aggregation is explicit: projects=[...] or project='*'. Grouped
        results name skipped projects and bound total/per-project rows. Omitted
        project keeps the existing session behavior; other actions reject scope.

        action → required params:
          create      → title (type defaults to task); the response names possible_duplicates (dry_run=True: only those)
          get         → ticket_id (full record: description, history, links)
          update      → ticket_id + fields to change (+ expected_updated_at to refuse stale writes).
                        description REPLACES the whole body: refused DESCRIPTION_WOULD_REPLACE when the
                        new text does not contain the stored one; confirm=True replaces anyway
          append      → ticket_id + description: ADDS to the body (ATOMIC — notes/reports/results; never clobbers)
          delete      → ticket_id previews deletion, confirm=True deletes and retains an audit snapshot
          history     → ticket_id, owner/admin only, includes deleted tickets (limit/offset)
          move        → ticket_id + status (any valid status for its type) (status='parked' also needs reason; optional revisit_by)
          list        → optional filters (type/status/priority/assignee/tags/grep); fields='full' for bodies
          list_tags   → show all unique tags with usage counts (useful before filtering by tags)
          close       → ticket_id (optional resolution: a terminal status, or a free-text closing note kept on the ticket)
          archive     → ticket_id archives THAT parked/closed ticket without admission; no id runs legacy stale sweep
          batch_archive → ticket_ids; preview by default, confirm=True to archive eligible parked/closed tickets
          unarchive   → ticket_id; restore without changing status, counted restores require allowance
          batch_move  → ticket_ids + status; confirm=True to execute (parked: one reason for the batch)
          batch_close → ticket_ids; confirm=True to execute (resolution as for close)
          claim       → ticket_id; renews your lease, refuses another live holder
          release     → ticket_id; holder only, expired lease is a no-op
          claim_next  → assignee; returns one highest-priority oldest eligible ticket, already leased

        Claims bump updated_at: re-read after claiming. For manual claiming, use update with expected_updated_at from your last read; CONFLICT means re-read. Append remains atomic and unguarded.

        Refusals name the workflow alternatives. To finish a ticket, use close."""
        _prefix_token = None
        try:
            list_answer = list_scope_answer(
                list_tickets_func, action, project=project, projects=projects,
                per_project_limit=per_project_limit, project_offset=project_offset,
                limit=limit, offset=offset, type_filter=type, status_filter=status,
                priority_filter=priority, assignee=assignee, tags=tags, grep=grep,
                include_archived=include_archived, fields=fields,
            )
            if list_answer is not None:
                return list_answer
            if action == "list" and grep is not None and len(grep) > MAX_GREP_LENGTH:
                return mcp_error(
                    "INVALID_ARGUMENT",
                    f"grep must be at most {MAX_GREP_LENGTH} characters; shorten the glob.",
                )
            if action in ("move", "batch_move") and resolution is not None:
                return mcp_error(
                    "INVALID_ARGUMENT",
                    "Use status without resolution for move or batch_move. "
                    "Use append with description to record a rationale, or close with "
                    "a free-text resolution to save a note and use the default terminal status.",
                )
            # Dual-format ref coercion (design 2026-07-27): a prefixed id
            # resolves its own project and OVERRIDES the project param —
            # unless the caller explicitly passed a DIFFERENT project, which
            # is a conflict we refuse rather than guess.
            try:
                _ref_project, ticket_id = coerce_ticket_ref(ticket_id, project, resolve_prefix_func)
                if not _same_project(_ref_project, project):
                    if project is not None:
                        return mcp_error('PROJECT_MISMATCH', f"Ticket ref belongs to project '{_ref_project}' but project='{project}' was passed. Drop the project param or use a numeric id.")
                    project = _ref_project
                if ticket_ids:
                    _parts = [x.strip() for x in str(ticket_ids).split(",") if x.strip()]
                    _coerced = [coerce_ticket_ref(x, project, resolve_prefix_func) for x in _parts]
                    _projects = {pr for pr, _ in _coerced if pr is not None} or {project}
                    if len(_projects) > 1:
                        return mcp_error('PROJECT_MISMATCH', f'Batch refs span multiple projects ({sorted(_projects)}) — batches are per-project.')
                    _only = _projects.pop()
                    if not _same_project(_only, project):
                        if project is not None:
                            return mcp_error('PROJECT_MISMATCH', f"Batch refs belong to project '{_only}' but project='{project}' was passed.")
                        project = _only
                    ticket_ids = ",".join(str(i) for _, i in _coerced)
            except TicketRefError as e:
                return mcp_error('INVALID_ARGUMENT', str(e))

            # Validation AFTER coercion: a prefixed ref may have just
            # supplied the project (review finding #5 — checking first
            # refused the headline BUG-188-with-no-project flow).
            project_check = check_project_func(project)
            if project_check:
                return project_check

            project_name = get_project_func(project)
            _prefix_token = _bind_display(
                project_name, get_prefix_func(project_name) if get_prefix_func else None
            )
            with get_db_func(
                project, require_write=action not in TICKET_READ_ACTIONS
            ) as conn:
                schema = _get_schema(project_name)

                if expected_updated_at is not None and action not in ("update", "delete"):
                    return mcp_error('EXPECTED_VERSION_NOT_APPLICABLE', 'expected_updated_at only guards update and delete — move/close have no stale-write protection yet (STOMPY-1579 follow-up)')

                if dry_run and action != "create":
                    return mcp_error('DRY_RUN_NOT_APPLICABLE', 'dry_run only applies to action="create"')

                if action == "delete":
                    result = delete_ticket(conn, schema, ticket_id, actor=_actor(), confirm=confirm,
                                           expected_updated_at=expected_updated_at)
                    if confirm:
                        refresh_ticket_cache(cache_invalidator_func, project_name, door="mcp")
                    return _safe_json(result)
                if action == "history":
                    audit = read_history(conn, schema, ticket_id, project=project_name,
                                         authorize=history_access_func, limit=limit,
                                         offset=0 if offset is None else offset)
                    return json.dumps(audit, ensure_ascii=False)

                if action == "create":
                    if not title:
                        return mcp_error('TITLE_REQUIRED', 'title is required for create')
                    prefix = get_prefix_func(project_name) if get_prefix_func else None
                    if dry_run:
                        hints = duplicates.find_possible_duplicates(
                            conn, schema, title, description, exclude_id=None, prefix=prefix
                        )
                        return _safe_json({"status": "dry_run", **duplicates.response_fields(hints)})
                    tag_list = [t.strip() for t in tags.split(",")] if tags else None
                    data = TicketCreate(
                        title=title,
                        description=description,
                        type=TicketType(type) if type else TicketType.task,
                        priority=Priority(priority) if priority else Priority.medium,
                        assignee=assignee,
                        tags=tag_list,
                    )
                    actor = _actor()
                    result = service.create_ticket(conn, schema, data, changed_by=actor)
                    creator = verified_creator(actor, result, personal_actor_func)
                    # 2455: after the commit, so a failed hint can never undo the create
                    hints = duplicates.find_possible_duplicates(
                        conn, schema, title, description, exclude_id=result.id, prefix=prefix
                    )
                    return _safe_json({
                        "status": "created",
                        "ticket": _card_with_size(_decorate(result)),
                        **duplicates.response_fields(hints),
                    }, creator=creator)

                elif action in {"claim", "release", "claim_next"}:
                    from stompy_ticketing.lease_actions import run_action

                    return _safe_json(run_action(
                        conn, schema, project_name, action, actor=_actor(), agent_label=agent_label,
                        ticket_id=ticket_id, ttl_minutes=ttl_minutes, assignee=assignee,
                    ))

                elif action == "get":
                    if not ticket_id:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id is required for get')
                    result = service.get_ticket(conn, schema, ticket_id)
                    if not result:
                        return not_found_error("Ticket", ticket_id)
                    if fields == "card":  # STOMPY-3721: orientation without the body
                        return _safe_json(_card_with_size(result))
                    return _safe_json(get_view(_decorate(result)))  # 3293: each fact once

                elif action == "append":
                    if not ticket_id or not description:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id and description are required for append')
                    try:
                        result = service.append_description(
                            conn, schema, ticket_id, description, changed_by=_actor()
                        )
                    except ValueError as ve:
                        return mcp_error('INVALID_ARGUMENT', str(ve))
                    if not result:
                        return not_found_error("Ticket", ticket_id)
                    # STOMPY-3721: a receipt, never the body. Echoing a 100k-char
                    # ticket turned a successful append into an oversized-result
                    # error, and a caller who believed it appended a duplicate.
                    receipt = _card_with_size(result)
                    receipt["appended_chars"] = len(description)
                    return _safe_json({"status": "appended", "ticket": receipt})

                elif action == "update":
                    if not ticket_id:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id is required for update')
                    if status:
                        return mcp_error('INVALID_ARGUMENT', f'Status changes require action="move", not "update". Use: ticket(action="move", ticket_id={ticket_id}, status="{status}")')
                    # STOMPY-2145. Every recognised field absent means there is
                    # nothing to write — and the caller almost certainly sent
                    # something we silently dropped. BUG-213: an agent passing
                    # comment="..." got `status: updated` and lost a full day of
                    # review notes, because FastMCP discards parameters the
                    # schema does not declare and the handler could not tell
                    # that apart from "update with no changes".
                    #
                    # Refuse. A write that wrote nothing is never a success
                    # (STOMPY-1876). Naming the accepted fields is what turns
                    # this from a wall into a signpost — and `append` is what
                    # the agents hitting this actually wanted.
                    if not any(v is not None for v in (title, description, priority, assignee, tags)):
                        return mcp_error('NOTHING_TO_UPDATE', 'update changes nothing: none of title, description, priority, assignee or tags was supplied. Any other parameter is silently discarded before it reaches the server, so a value you passed may have been dropped.', {'hint': 'to add commentary or a report to a ticket use action="append" with description=... (atomic, never clobbers concurrent edits); to change status use action="move"'})
                    tag_list = [t.strip() for t in tags.split(",")] if tags else None
                    data = TicketUpdate(
                        title=title,
                        description=description,
                        priority=Priority(priority) if priority else None,
                        assignee=assignee,
                        tags=tag_list,
                    )
                    try:
                        result = service.update_ticket(
                            conn, schema, ticket_id, data,
                            expected_updated_at=expected_updated_at,
                            changed_by=_actor(),
                            confirm=confirm,
                        )
                    except service.DescriptionWouldReplace as w:
                        return recoverable_error(
                            "DESCRIPTION_WOULD_REPLACE",
                            str(w),
                            [
                                'To add a note or report: action="append" with description=...',
                                "To replace the body on purpose: repeat the update with confirm=true",
                            ],
                            {"stored_length": w.stored_length},
                        )
                    except service.Conflict as c:
                        return _safe_json({
                            "success": False,
                            "error": "CONFLICT",
                            "message": str(c),
                            "expected_updated_at": c.expected_updated_at,
                            "current_updated_at": c.current_updated_at,
                            "hint": "re-read with action=\"get\", merge, retry — or action=\"append\" for reports",
                        })
                    if not result:
                        return not_found_error("Ticket", ticket_id)
                    return _safe_json({"status": "updated", "ticket": _card_with_size(_decorate(result))})

                elif action == "move":
                    if not ticket_id or not status:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id and status are required for move')
                    result = service.transition_ticket(
                        conn, schema, ticket_id, status, changed_by=_actor(),
                        reason=reason, revisit_by=revisit_by,
                    )
                    if not result:
                        return not_found_error("Ticket", ticket_id)

                    return _safe_json(move_answer(result, schema, status, notify_resolution_func))

                elif action == "list":
                    result = legacy_list(
                        service, conn, schema, type_filter=type, status_filter=status,
                        priority_filter=priority, assignee=assignee, tags=tags, grep=grep,
                        limit=limit, offset=offset, include_archived=include_archived, fields=fields,
                    )
                    return _safe_json(result)

                elif action == "list_tags":
                    result = service.list_tags(conn, schema, include_archived=include_archived)
                    return _safe_json({"tags": result, "total": len(result)})

                elif action in {"archive", "batch_archive", "unarchive"}:
                    result = archive_action(service, conn, schema, action, ticket_id,
                                            ticket_ids, confirm, _actor(), project_name)
                    return result if isinstance(result, str) else _safe_json(result)

                elif action == "close":
                    if not ticket_id:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id is required for close')
                    result = service.close_ticket(
                        conn, schema, ticket_id, resolution=resolution, changed_by=_actor(),
                    )
                    if not result:
                        return not_found_error("Ticket", ticket_id)
                    answer = {"status": "closed", "ticket": _status_change(result)}
                    if result.note_kept is not None:
                        answer["note_kept"] = result.note_kept
                        answer["closed_as"] = result.status
                        if result.unchanged is True:
                            answer["unchanged"] = True
                        if result.message:
                            answer["message"] = result.message
                    return _safe_json(answer)

                elif action == "batch_move":
                    if not ticket_ids or not status:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_ids and status are required for batch_move')
                    try:
                        parsed_ids = [int(x.strip()) for x in ticket_ids.split(",")]
                    except ValueError:
                        return mcp_error('INVALID_ARGUMENT', 'ticket_ids must be comma-separated integers')
                    result = service.batch_transition(
                        conn, schema, parsed_ids, status,
                        confirm=confirm, changed_by=_actor(),
                        reason=reason, revisit_by=revisit_by,
                    )
                    return _safe_json(result)

                elif action == "batch_close":
                    if not ticket_ids:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_ids is required for batch_close')
                    try:
                        parsed_ids = [int(x.strip()) for x in ticket_ids.split(",")]
                    except ValueError:
                        return mcp_error('INVALID_ARGUMENT', 'ticket_ids must be comma-separated integers')
                    result = service.batch_close(
                        conn, schema, parsed_ids,
                        confirm=confirm,
                        resolution=resolution,
                        changed_by=_actor(),
                    )
                    return _safe_json(result)

                else:
                    return mcp_error('UNKNOWN_ACTION', f'Unknown action: {action}', {'valid_actions': ['create', 'get', 'update', 'append', 'move', 'list', 'list_tags', 'close', 'archive', 'batch_archive', 'unarchive', 'batch_move', 'batch_close', 'claim', 'release', 'claim_next', 'delete', 'history']})

        except AuditRefusal as e:
            return mcp_error(e.code, str(e))
        except (LeaseRefused, ArchiveRefused) as e:
            payload = e.payload()
            return mcp_error(payload.pop("error"), payload.pop("message"), payload)
        except ParkArgumentError as e:
            return recoverable_error(
                "PARK_ARGUMENT",
                str(e),
                [
                    "Pass reason='why this is deliberately not now'",
                    "revisit_by, if given, is an ISO date: YYYY-MM-DD",
                ],
            )
        except InvalidTransitionError as e:
            return mcp_error("INVALID_TRANSITION", str(e), {"error_type": "InvalidTransition", "allowed_next": getattr(e, "allowed_next", []), "next": ("Choose a terminal resolution from allowed_next" if action == "close" else "Choose any listed status for this ticket type, or use close for its default terminal")})
        except ValueError as e:
            return mcp_error('INVALID_ARGUMENT', str(e), {'error_type': 'ValueError'})
        except Exception as e:
            return caught_error_answer(
                e, "ticket", code="TICKET_FAILED", failed="Ticket operation failed",
                prefix="Ticket operation failed",
            )
        finally:
            if _prefix_token is not None:
                _unbind_display(_prefix_token)

    register_ticket_read(mcp_instance, ticket, READ_ONLY)

    @mcp_instance.tool(title="Manage Ticket Links", annotations=WRITE)
    async def ticket_link(
        action: Literal['add', 'remove', 'list'],
        ticket_id: Annotated[Optional[Union[int, str]], Field(description='Numeric or prefixed ID, or ticket URL.')] = None,
        target_id: Annotated[Optional[Union[int, str]], Field(description='Same-project ID or ticket URL.')] = None,
        link_type: Annotated[
            Optional[str],
            WithJsonSchema({"anyOf": [
                {"description": "target_id", "type": "string", "enum": [t.value for t in LinkType]},
                {"description": "context_label", "type": "string", "enum": [t.value for t in ContextLinkType]},
                {"type": "null"},
            ]}),
            Field(description="Default related. Use references only with context_label."),
        ] = None,
        link_id: Optional[int] = None,
        project: Optional[str] = None,
        context_label: Optional[str] = None,
        context_version: Annotated[Optional[str], Field(description="Exact version or latest (default).")] = None,
    ) -> str:
        """Link tickets to other tickets or to contexts. Pass project= on every call.

        Choose one target:
          ticket to ticket: target_id (link_type: blocks/parent/related/duplicate)
          ticket to context: context_label (link_type: requires/implements/references/updates/related)

        Actions:
          add    → ticket_id + target_id or context_label
          remove → link_id (+ ticket_id: only if that ticket is an endpoint)
          list   → ticket_id (returns all links)"""
        _lk_prefix_token = None
        try:
            _src_project, ticket_id = coerce_ticket_ref(ticket_id, project, resolve_prefix_func)
            if not _same_project(_src_project, project):
                if project is not None:
                    return mcp_error('PROJECT_MISMATCH', f"Source ref belongs to project '{_src_project}' but project='{project}' was passed.")
                project = _src_project
            _tgt_project, target_id = coerce_ticket_ref(target_id, project, resolve_prefix_func)
            if target_id is not None and not _same_project(_tgt_project, project):
                # minimal: cross-project links need a target_ref column on
                # ticket_links (FKs are per-schema). Explicit refusal, not a
                # silent mangle — revisit with the follow-up ticket.
                return mcp_error('PROJECT_MISMATCH', f"Cross-project links are not supported yet (target resolves to '{_tgt_project}', source is '{project}'). Reference the ticket id in the description for now.")
        except TicketRefError as e:
            return mcp_error('INVALID_ARGUMENT', str(e))

        project_check = check_project_func(project)
        if project_check:
            return project_check

        try:
            project_name = get_project_func(project)
            _lk_prefix_token = _bind_display(
                project_name, get_prefix_func(project_name) if get_prefix_func else None
            )
            with get_db_func(
                project, require_write=action not in TICKET_LINK_READ_ACTIONS
            ) as conn:
                schema = _get_schema(project_name)

                if action == "add":
                    if not ticket_id:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id is required for link add')
                    if (target_id is None) == (context_label is None):
                        return mcp_error('INVALID_ARGUMENT', 'Provide exactly one of target_id or context_label.')
                    kind = "related" if link_type is None else link_type
                    if context_label is not None:
                        if kind not in {e.value for e in ContextLinkType}:
                            return mcp_error('INVALID_ARGUMENT', f"Invalid context link_type {kind!r}. Use requires for a dependency.")
                        version = "latest" if context_version is None else context_version
                        if not context_label.strip() or not version.strip():
                            return mcp_error('INVALID_ARGUMENT', 'context_label and context_version must be nonblank.')
                        data = ContextLinkCreate(context_label=context_label, context_version=version, link_type=kind)
                        result = service.add_context_link(conn, schema, ticket_id, data, changed_by=_actor())
                        return _safe_json({"status": "linked", "context_link": result.model_dump()})
                    if context_version is not None:
                        return mcp_error('INVALID_ARGUMENT', 'context_version requires context_label.')
                    if kind not in {e.value for e in LinkType}:
                        return mcp_error('INVALID_LINK_TYPE', ticket_link_type_message(kind))
                    data = TicketLinkCreate(target_id=target_id, link_type=kind)
                    result = service.add_link(conn, schema, ticket_id, data, changed_by=_actor())
                    return _safe_json({"status": "linked", "link": result.model_dump()})

                elif action == "remove":
                    if not link_id:
                        return mcp_error('LINK_ID_REQUIRED', 'link_id is required for remove')
                    # Try ticket-to-ticket link first, then context link
                    # STOMPY-2985: a given ticket_id scopes the removal to its own links.
                    actor = _actor()
                    removed = service.remove_link(conn, schema, link_id, ticket_id=ticket_id, changed_by=actor)
                    if not removed:
                        removed = service.remove_context_link(
                            conn, schema, link_id, ticket_id=ticket_id, changed_by=actor
                        )
                    if not removed:
                        return mcp_error('LINK_NOT_FOUND', f'Link {link_id} not found')
                    return _safe_json({"status": "removed", "link_id": link_id})

                elif action == "list":
                    if not ticket_id:
                        return mcp_error('TICKET_ID_REQUIRED', 'ticket_id is required for list')
                    ticket_links = service.list_links(conn, schema, ticket_id)
                    context_links = service.list_context_links_for_ticket(conn, schema, ticket_id)
                    return _safe_json({
                        "ticket_id": ticket_id,
                        "ticket_links": [l.model_dump() for l in ticket_links],
                        "context_links": [l.model_dump() for l in context_links],
                    })

                else:
                    return mcp_error('UNKNOWN_ACTION', f'Unknown action: {action}', {'valid_actions': ['add', 'remove', 'list']})

        except AuditRefusal as e:
            return mcp_error(e.code, str(e))
        except LinkRefusedError as e:
            # error_type stays "ValueError": the host books that as a client refusal.
            return mcp_error(e.code, str(e), {'error_type': 'ValueError', 'code': e.code})
        except LinkAlreadyExistsError as e:
            return mcp_error('ALREADY_LINKED', str(e), {'error_type': 'ALREADY_LINKED'})
        except Exception as e:
            return caught_error_answer(
                e, "ticket_link", code="LINK_FAILED", failed="Link operation failed",
                prefix="Link operation failed",
            )
        finally:
            if _lk_prefix_token is not None:
                _unbind_display(_lk_prefix_token)

    @mcp_instance.tool(title="View Ticket Board", annotations=READ_ONLY)
    async def ticket_board(
        view: Annotated[Literal['kanban', 'summary', 'compact'], Field(description='kanban: preview cards; summary: counts; compact: ID/title/priority. Use ticket_read get for full descriptions.')] = "kanban",
        type: Optional[Literal['task', 'bug', 'feature', 'decision']] = None,
        status: Optional[str] = None,
        include_terminal: Annotated[bool, Field(description='Include terminal AND parked statuses; omitted excludes both.')] = False,
        include_archived: bool = False,
        limit: Annotated[Optional[int], Field(description='Max tickets per column; default 10, 0 means all.')] = None,
        project: Optional[str] = None,
    ) -> str:
        """Ticket board grouped by status. Excludes terminal statuses (done, cancelled, resolved, wont_fix, shipped, rejected, decided, deferred) AND parked by default — pass include_terminal=true to show them."""
        project_check = check_project_func(project)
        if project_check:
            return project_check

        _bd_tok = None
        try:
            project_name = get_project_func(project)
            _bd_tok = _bind_display(
                project_name, get_prefix_func(project_name) if get_prefix_func else None
            )
            # One retry on Neon idle-conn drop (SSL connection closed).
            # Context manager is re-entered to obtain a fresh connection.
            last_op_error: Optional[Exception] = None
            for attempt in range(2):
                try:
                    with get_db_func(project, require_write=False) as conn:
                        schema = _get_schema(project_name)
                        result = service.board_view(
                            conn, schema,
                            type_filter=type,
                            view=view,
                            status_filter=status,
                            include_terminal=include_terminal,
                            include_archived=include_archived,
                            limit=limit,
                            fields="card",  # STOMPY-3284: preview, not the body
                        )
                        return _safe_json(result)
                except _OperationalError as op_err:
                    last_op_error = op_err
                    if attempt == 0 and not is_statement_cancel(op_err):
                        _time.sleep(0.1)
                        continue
                    raise
            # Defensive: should not reach here (loop either returns or raises)
            raise last_op_error or RuntimeError("board_view retry loop fell through")

        except Exception as e:
            return caught_error_answer(
                e, "ticket_board", code="BOARD_UNAVAILABLE", failed="Board view failed",
                prefix="Board view failed",
            )
        finally:
            if _bd_tok is not None:
                _unbind_display(_bd_tok)

    @mcp_instance.tool(title="Search Tickets", annotations=READ_ONLY)
    async def ticket_search(
        query: str,
        type: Optional[Literal['task', 'bug', 'feature', 'decision']] = None,
        status: Optional[str] = None,
        limit: int = 20,
        include_archived: bool = False,
        regex: Annotated[str, Field(description="RE2 post-filter on the result set's title and description (case-insensitive; no look-around or backreferences).")] = "",
        project: Annotated[Optional[str], Field(description="Omit or use '*' for every readable project; requires host aggregate support.")] = None,
        fields: Annotated[Optional[Literal['card', 'full']], Field(description='card previews by default; full includes description bodies.')] = None,
        projects: Annotated[Optional[List[str]], Field(description='1-20 explicit project names/addresses; cannot combine with project.')] = None,
        per_project_limit: Annotated[int, Field(description='Per-project result cap: 1-100.')] = 20,
        project_offset: Annotated[int, Field(description='All-project discovery offset; omit for the first project page.')] = 0,
    ) -> str:
        """Full-text search (BM25) over tickets. Omit project to search every project you can read in bounded project pages; projects=[...] selects explicit scopes. The host applies per-project and total caps, and names skipped projects with their refusal. CARDS by default; fields='full' includes bodies. Archived tickets are excluded by default. regex narrows the result set by title/body match."""
        _sr_tok = None
        try:
            if search_tickets_func is not None:
                scoped_answer = shared_search(
                    search_tickets_func, query=query, project=project, projects=projects,
                    type_filter=type, status_filter=status, limit=limit,
                    per_project_limit=per_project_limit, project_offset=project_offset,
                    include_archived=include_archived, regex=regex, fields=fields,
                )
                if scoped_answer is not None:
                    return scoped_answer
            if needs_scope_host(project, projects, per_project_limit, project_offset):
                return mcp_error("SEARCH_FAILED", "This host does not support multi-project search yet; specify one project.")
            project_name = get_project_func(project)
            project_check = check_project_func(project_name)
            if project_check:
                return project_check

            compiled_regex = None
            if regex:
                try:
                    compiled_regex = compile_search_regex(regex)
                except ValueError as exc:
                    return mcp_error('INVALID_ARGUMENT', str(exc))

            _sr_tok = _bind_display(
                project_name, get_prefix_func(project_name) if get_prefix_func else None
            )
            fetch_limit = limit * 3 if compiled_regex else limit
            with get_db_func(project_name, require_write=False) as conn:
                schema = _get_schema(project_name)
                want = fields or "card"
                # regex matches against the BODY, so fetch full rows to
                # filter on and project to cards afterwards (STOMPY-1923).
                result = service.search_tickets(
                    conn, schema, query,
                    type_filter=type,
                    status_filter=status,
                    limit=fetch_limit,
                    include_archived=include_archived,
                    fields="full" if compiled_regex else want,
                )
                if compiled_regex and result.tickets:
                    result.tickets = [
                        t for t in result.tickets
                        if compiled_regex.search(t.title or "") or compiled_regex.search(t.description or "")
                    ][:limit]
                    result.total = len(result.tickets)
                    if want != "full":
                        result.tickets = [TicketService.to_card(t) for t in result.tickets]
                return _safe_json(result)

        except Exception as e:
            return caught_error_answer(
                e, "ticket_search", code="SEARCH_FAILED", failed="Search failed",
                prefix="Search failed",
            )
        finally:
            if _sr_tok is not None:
                _unbind_display(_sr_tok)
