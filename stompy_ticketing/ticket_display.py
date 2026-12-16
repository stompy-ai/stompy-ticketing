"""Ticket display IDs and presentation, shared without changing stored metadata."""

import contextvars
from typing import Any

from stompy_ticketing.refs import format_display_id
from stompy_ticketing.ticket_answers import present_answer, present_ticket_fields

# Request-local presentation is shared by the registered tool closures. These
# objects are re-exported from mcp_tools for its existing binding/test contract.
_display_prefix: contextvars.ContextVar = contextvars.ContextVar("_display_prefix", default=None)
_url_project: contextvars.ContextVar = contextvars.ContextVar("_url_project", default=None)


def _cards(obj, *, rest, present):
    if isinstance(obj, dict):
        if present:
            present_ticket_fields(obj)
        if isinstance(obj.get("id"), int) and "title" in obj and "status" in obj:
            yield obj
        for key, value in obj.items():
            if rest and key == "metadata":
                continue
            yield from _cards(value, rest=rest, present=present and key != "metadata")
    elif isinstance(obj, list):
        for value in obj:
            yield from _cards(value, rest=rest, present=present)


def _decorate_display_ids(obj: Any, get_prefix, *, rest=False) -> Any:
    """Resolve once at the first card, before the host stamps URLs (1929)."""
    cards = _cards(obj, rest=rest, present=not rest)
    for index, card in enumerate(cards):
        if index == 0:
            prefix = get_prefix()
        if prefix:
            card.setdefault("display_id", format_display_id(prefix, card["id"]))
    return obj


def decorate_rest_tickets(payload, project, get_prefix):
    """Use the addressed project without MCP presentation or ambient state."""
    return _decorate_display_ids(payload, lambda: get_prefix(project), rest=True)


def display_answer(data, creator):
    """Apply the shared card rules before restoring the verified self-create id."""
    if hasattr(data, "model_dump"):
        data = data.model_dump()
    elif hasattr(data, "dict"):
        data = data.dict()
    data = _decorate_display_ids(present_answer(data), _display_prefix.get)
    if creator is not None:
        data["ticket"]["created_by"] = creator
    return data
