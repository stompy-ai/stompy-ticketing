"""Ticket display IDs and presentation, shared without changing stored metadata."""

import contextvars
from typing import Any

from stompy_ticketing.refs import format_display_id
from stompy_ticketing.ticket_answers import present_answer, present_ticket_fields

# Request-local presentation is shared by the registered tool closures. These
# objects are re-exported from mcp_tools for its existing binding/test contract.
_display_prefix: contextvars.ContextVar = contextvars.ContextVar("_display_prefix", default=None)
_url_project: contextvars.ContextVar = contextvars.ContextVar("_url_project", default=None)


def _decorate_display_ids(obj: Any, prefix, *, present: bool = True) -> Any:
    """Recursively add display_id to anything that looks like a ticket dict.

    Runs BEFORE the host's stamper (STOMPY-1929) so a card already carries the
    display_id its address is built from.
    """
    if isinstance(obj, dict):
        if present:
            present_ticket_fields(obj)
        if (
            prefix
            and isinstance(obj.get("id"), int)
            and "title" in obj
            and "status" in obj
        ):
            obj.setdefault("display_id", format_display_id(prefix, obj["id"]))
        for key, value in obj.items():
            _decorate_display_ids(value, prefix, present=present and key != "metadata")
    elif isinstance(obj, list):
        for v in obj:
            _decorate_display_ids(v, prefix, present=present)
    return obj


def display_answer(data, creator):
    """Apply the shared card rules before restoring the verified self-create id."""
    if hasattr(data, "model_dump"):
        data = data.model_dump()
    elif hasattr(data, "dict"):
        data = data.dict()
    data = _decorate_display_ids(present_answer(data), _display_prefix.get())
    if creator is not None:
        data["ticket"]["created_by"] = creator
    return data
