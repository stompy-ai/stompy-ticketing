"""Pydantic request/response models for stompy-ticketing."""

from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError


# --------------------------------------------------------------------------- #
# Enums                                                                       #
# --------------------------------------------------------------------------- #


class TicketType(str, Enum):
    task = "task"
    bug = "bug"
    feature = "feature"
    decision = "decision"


class Priority(str, Enum):
    urgent = "urgent"
    high = "high"
    medium = "medium"
    low = "low"
    none = "none"


class LinkType(str, Enum):
    blocks = "blocks"
    parent = "parent"
    related = "related"
    duplicate = "duplicate"


class ContextLinkType(str, Enum):
    requires = "requires"
    implements = "implements"
    references = "references"
    updates = "updates"
    related = "related"


# --------------------------------------------------------------------------- #
# Request models                                                              #
# --------------------------------------------------------------------------- #


class TicketWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def ignore_unused_controls_and_empty_text(cls, value):
        from stompy_ticketing.ticket_text import (
            CONTENT_FIELDS, OPTIONAL_CONTROLS, field_hint,
        )

        if not isinstance(value, dict):
            return value
        unused = value.keys() - cls.model_fields.keys()
        ignored = unused & OPTIONAL_CONTROLS
        ignored.update(k for k in unused & CONTENT_FIELDS if value[k] in (None, ""))
        extra = unused - ignored
        if extra and extra <= CONTENT_FIELDS | {"comment"}:
            message = f"Unexpected fields: {', '.join(sorted(extra))}. {field_hint(None, extra)}"
            raise PydanticCustomError("extra_forbidden", message)
        return {k: v for k, v in value.items() if k not in ignored}


class TicketCreate(TicketWrite):
    title: str = Field(..., min_length=1, max_length=500)
    description: Optional[str] = None
    type: TicketType = TicketType.task
    priority: Priority = Priority.medium
    assignee: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = None


class TicketUpdate(TicketWrite):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    description: Optional[str] = None
    type: Optional[TicketType] = None
    priority: Optional[Priority] = None
    assignee: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None
    # STOMPY-2961: optimistic guard for the REST door (the MCP door passes it as
    # a kwarg). Never a stored column; a stale value raises TicketService.Conflict.
    expected_updated_at: Optional[float] = None
    # STOMPY-2394: opt-in to REPLACE a non-empty description the new text does
    # not contain. Never a stored column; without it TicketService raises
    # DescriptionWouldReplace and writes nothing.
    confirm: bool = False


class TicketTransition(TicketWrite):
    status: str
    # STOMPY-1746: required when status == "parked"; revisit_by is an ISO date.
    reason: Optional[str] = None
    revisit_by: Optional[str] = None
    note: Optional[str] = None

    @model_validator(mode="after")
    def normalize_note(self):
        from stompy_ticketing.ticket_text import move_reason

        self.reason = move_reason(self.status, self.reason, self.note, self.revisit_by)
        return self


def ticket_link_type_message(kind: object) -> str:
    allowed = ", ".join(member.value for member in LinkType)
    # Only echo known names. Unknown input could contain arbitrary private text.
    name = f" {kind!r}" if kind in tuple(ContextLinkType) else ""
    return f"Invalid ticket link_type{name}. For target_id use {allowed}."


class TicketLinkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: int
    link_type: LinkType = LinkType.related

    @field_validator("link_type", mode="before")
    @classmethod
    def validate_ticket_link_type(cls, value, info: ValidationInfo):
        # REST also tries this union branch for context links.
        if "target_id" in info.data and value not in tuple(LinkType):
            raise PydanticCustomError("INVALID_LINK_TYPE", ticket_link_type_message(value))
        return value


class ContextLinkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context_label: str = Field(pattern=r"\S")
    context_version: str = Field(default="latest", pattern=r"\S")
    link_type: ContextLinkType = ContextLinkType.related


class BatchMoveRequest(TicketTransition):
    ticket_ids: List[int] = Field(..., min_length=1, max_length=50)
    confirm: bool = False


class BatchCloseRequest(TicketWrite):
    status: Optional[str] = None
    ticket_ids: List[int] = Field(..., min_length=1, max_length=50)
    confirm: bool = False
    # The closing note, kept on each ticket (STOMPY-2095); a terminal status name
    # targets that status. Once stored as the actor (STOMPY-2380): never an identity.
    note: Optional[str] = None
    resolution: Optional[str] = None
    reason: Optional[str] = None


MAX_GREP_LENGTH = 200


class TicketListFilters(BaseModel):
    grep: Optional[str] = Field(default=None, max_length=MAX_GREP_LENGTH)  # fnmatch title glob, applied before paging
    type: Optional[TicketType] = None
    status: Optional[str] = None
    priority: Optional[Priority] = None
    assignee: Optional[str] = None
    search: Optional[str] = None
    tags: Optional[str] = None  # Comma-separated, match ANY tag via LIKE
    limit: int = Field(20, ge=1, le=200)
    offset: int = Field(0, ge=0)
    include_archived: bool = False


# --------------------------------------------------------------------------- #
# Response models                                                             #
# --------------------------------------------------------------------------- #


class TicketHistoryEntry(BaseModel):
    id: int
    field_name: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    # MCP get, description_appended rows: the section's full length, with
    # new_value cut to its head (the whole text is in description, 3293).
    new_value_chars: Optional[int] = None
    changed_by: Optional[str] = None  # str(internal_id) — identity, never a note (1594)
    changed_by_display: Optional[str] = None  # resolved at read time by the host
    changed_at: Optional[float] = None


class TicketLinkResponse(BaseModel):
    @classmethod
    def from_context(cls, link: "ContextLinkResponse") -> "TicketLinkResponse":
        return cls(
            kind="context", direction="outgoing", relation=link.link_type,
            id=link.id, ticket_id=link.ticket_id, context_label=link.context_label,
            context_version=link.context_version, link_type=link.link_type,
            created_at=link.created_at,
        )

    id: int
    # "ticket" (ticket_links row) | "context" (ticket_context_links row; the
    # REST list adds these, source_id/target_id/peer_* are null for them).
    kind: str = "ticket"
    source_id: Optional[int] = None
    target_id: Optional[int] = None
    ticket_id: Optional[int] = None  # context rows: the ticket the link hangs on
    context_label: Optional[str] = None
    context_version: Optional[str] = None
    link_type: str
    created_at: Optional[float] = None
    # Denormalized endpoint info: each *_title/_status belongs to the ticket
    # named by the matching *_id, whichever end is being read (STOMPY-2843).
    source_title: Optional[str] = None
    source_status: Optional[str] = None
    target_title: Optional[str] = None
    target_status: Optional[str] = None
    # Viewer-relative: the COUNTERPART of the ticket this row was read from.
    direction: Optional[str] = None  # "outgoing" (viewed is source) | "incoming"
    relation: Optional[str] = None  # link_type, or "blocked_by" for incoming blocks
    peer_id: Optional[int] = None
    peer_title: Optional[str] = None
    peer_status: Optional[str] = None


class CardLink(BaseModel):
    """A ticket link on a board card (fields="card", STOMPY-3284): the
    counterpart only. relation/direction mean what they mean on the full row;
    the peer's title is one ticket(get) away."""

    # A full link row must never validate as a card link (REST re-validates).
    model_config = ConfigDict(extra="forbid")

    peer_id: int
    relation: str
    direction: str
    peer_status: Optional[str] = None


def _unset(v: Any) -> bool:
    return v is None


class TicketResponse(BaseModel):
    # Transient close receipt, never inferred from the request or a later GET.
    closed_as: Optional[str] = Field(None, exclude_if=_unset)
    note_kept: Optional[bool] = Field(None, exclude_if=_unset)
    unchanged: Optional[bool] = Field(None, exclude_if=_unset)
    message: Optional[str] = Field(None, exclude_if=_unset)
    id: int
    title: str
    description: Optional[str] = None
    description_chars: Optional[int] = Field(None, exclude_if=_unset)
    description_preview: Optional[str] = Field(
        None,
        description=(
            "Card-sized excerpt of description on card projections, "
            "and there whenever a description exists; equals description when "
            "nothing was cut. A display value must not wear a data name "
            "(STOMPY-1519)."
        ),
    )
    type: str
    status: str
    priority: str
    assignee: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = None
    created_by: Optional[str] = None  # str(internal_id) of the filer (STOMPY-1594)
    created_by_display: Optional[str] = None  # resolved at read time by the host
    created_at: Optional[float] = None
    updated_at: Optional[float] = None
    closed_at: Optional[float] = None
    archived_at: Optional[float] = None
    claimed_by: Optional[Dict[str, Any]] = None
    claimed_at: Optional[float] = None
    claimed_until: Optional[float] = None
    history: List[TicketHistoryEntry] = Field(default_factory=list)
    # Full rows everywhere except board cards, which carry CardLinks and
    # context labels, capped, with the totals set only when capped (3284).
    links: List[Union[TicketLinkResponse, CardLink]] = Field(default_factory=list)
    context_links: List[Union["ContextLinkResponse", str]] = Field(default_factory=list)
    links_total: Optional[int] = Field(None, exclude_if=_unset)
    context_links_total: Optional[int] = Field(None, exclude_if=_unset)


class ContextLinkResponse(BaseModel):
    id: int
    ticket_id: int
    context_label: str
    context_version: str
    link_type: str
    created_at: Optional[float] = None
    # Denormalized for display (fetched from ticket row)
    ticket_title: Optional[str] = None
    ticket_status: Optional[str] = None


# Resolve forward reference for context_links in TicketResponse
TicketResponse.model_rebuild()


class TicketListResponse(BaseModel):
    tickets: List[TicketResponse]
    total: int
    limit: int = 20
    offset: int = 0
    has_more: bool = False
    by_status: Optional[Dict[str, int]] = None
    by_type: Optional[Dict[str, int]] = None


class CompactTicket(BaseModel):
    """Minimal ticket representation for compact board views."""

    id: int
    title: str
    type: str
    status: str
    priority: str
    assignee: Optional[str] = None


class BoardColumn(BaseModel):
    status: str
    count: int
    tickets: List[TicketResponse] = Field(default_factory=list)
    compact_tickets: List[CompactTicket] = Field(default_factory=list)
    has_more: bool = False
    # Number of tickets in this column not included in the response due to
    # the per-column limit. count == len(tickets) + truncated_count.
    truncated_count: int = 0


class BoardView(BaseModel):
    columns: List[BoardColumn]
    total: int
    type_filter: Optional[str] = None
    include_archived: bool = False
    archived_count: int = 0
    view: str = "kanban"
    limit_per_column: Optional[int] = None


class SearchResult(BaseModel):
    tickets: List[TicketResponse]
    total: int
    query: str
    include_archived: bool = False


class BatchItemResult(BaseModel):
    ticket_id: int
    success: bool
    error: Optional[str] = None
    old_status: Optional[str] = None
    new_status: Optional[str] = None
    unchanged: Optional[bool] = Field(None, exclude_if=_unset)
    message: Optional[str] = Field(None, exclude_if=_unset)
    would_append_note: Optional[bool] = Field(None, exclude_if=_unset)
    closed_as: Optional[str] = Field(None, exclude_if=_unset)
    note_kept: Optional[bool] = None  # batch_close: free-text resolution kept (STOMPY-2095)


class BatchOperationResult(BaseModel):
    action: str
    total: int
    succeeded: int
    failed: int
    results: List[BatchItemResult] = Field(default_factory=list)
    dry_run: bool = True
