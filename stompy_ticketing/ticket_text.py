"""One vocabulary for text on ticket actions. Never echo a submitted value."""

from stompy_ticketing.tool_actions import TICKET_READ_ACTIONS

CLOSE_FIELDS = ("resolution", "reason", "note")
PARK_FIELDS = ("status", "reason", "revisit_by")
TEXT_FIELDS = {
    "create": ("title", "description", "type", "priority", "assignee", "tags"),
    "update": ("title", "description", "priority", "assignee", "tags"),
    "append": ("description",),
    "claim": ("agent_label",),
    "claim_next": ("agent_label", "assignee"),
    "release": ("agent_label",),
    "close": CLOSE_FIELDS,
    "batch_close": CLOSE_FIELDS,
    "move": PARK_FIELDS,
    "batch_move": PARK_FIELDS,
    "delete": (),
    "archive": (),
    "batch_archive": (),
    "unarchive": (),
    "get": ("fields",),
    "list": ("type", "status", "priority", "assignee", "tags", "grep", "fields"),
    "list_tags": (),
    "history": (),
}
# Agents often include these controls on every request. Only their consumers
# (leases, read projections and list filtering) should interpret them.
OPTIONAL_CONTROLS = frozenset({"agent_label", "fields", "grep"})
ALL_TEXT = frozenset().union(*TEXT_FIELDS.values())
CONTENT_FIELDS = ALL_TEXT - OPTIONAL_CONTROLS


def present(value):
    return bool(value.strip()) if isinstance(value, str) else bool(value)


METADATA_FIELDS = frozenset({"assignee", "priority", "tags", "type"})


def field_hint(action, unused):
    hints = []
    metadata = METADATA_FIELDS.intersection(unused)
    if "assignee" in metadata and action in {"claim", "release"}:
        hints.append("A claim always assigns the lease to the calling account.")
    if metadata:
        operation = "REST update (PATCH)" if "type" in metadata else "update"
        hints.append(f"Use {operation} with {', '.join(sorted(metadata))} to edit the ticket.")
    if "status" in unused:
        hints.append('Use action="move" for status changes.')
    if set(unused) - metadata:
        hints.append(
            "Use append with description for commentary or close with resolution for a note."
        )
    return " ".join(hints)


def check_text(action, values):
    if action in TICKET_READ_ACTIONS or action not in TEXT_FIELDS:
        return  # Only writes can discard content. The dispatcher owns unknown actions.
    allowed = TEXT_FIELDS[action]
    unused = sorted(k for k in CONTENT_FIELDS.difference(allowed) if present(values.get(k)))
    if unused:
        hint = field_hint(action, unused)
        raise ValueError(f"{action} does not accept {', '.join(unused)}. {hint}")


def closing_text(*sources):
    """Combine legacy query, body and MCP spellings without choosing a winner."""
    notes = [
        (key, source[key]) for source in sources for key in CLOSE_FIELDS if present(source.get(key))
    ]
    if len({value for _, value in notes}) > 1:
        names = ", ".join(key for key, _ in notes)
        raise ValueError(f"Different closing texts in {names}. Pass one resolution.")
    return notes[0][1] if notes else None
