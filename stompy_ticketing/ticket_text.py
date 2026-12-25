"""One vocabulary for text on ticket actions. Never echo a submitted value."""

import re
from dataclasses import dataclass

from stompy_ticketing.tool_actions import TICKET_READ_ACTIONS

CLOSE_FIELDS = ("status", "resolution", "reason", "note")
PARK_FIELDS = ("status", "reason", "note", "revisit_by")
TEXT_FIELDS = {
    "create": ("title", "description", "type", "priority", "assignee", "tags"),
    "update": ("title", "description", "type", "priority", "assignee", "tags"),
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


METADATA_FIELDS = frozenset({"assignee", "priority", "tags", "type", "title"})


def field_hint(action, unused):
    hints = []
    metadata = METADATA_FIELDS.intersection(unused)
    if "assignee" in metadata and action in {"claim", "release"}:
        hints.append("A claim always assigns the lease to the calling account.")
    if metadata:
        hints.append(f'Use action="update" with {", ".join(sorted(metadata))} to edit the ticket.')
    if "status" in unused:
        hints.append('Use action="move" with status on an existing ticket.')
    if "revisit_by" in unused:
        hints.append('Use action="move" with status="parked", reason and revisit_by (YYYY-MM-DD).')
    if "resolution" in unused:
        hints.append(
            'Use action="close" with status for the final status and reason for text. For commentary alone use action="append" with description.'
        )
    if set(unused) - metadata - {"status", "resolution", "revisit_by"}:
        hints.append(
            'For commentary use action="append" with description. '
            'For a closing note use action="close" with reason.'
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


@dataclass(frozen=True)
class CloseIntent:
    status: str | None
    note: str | None


def parse_close(*sources):
    """Separate status from prose. Leave type checks to each locked ticket."""
    from stompy_ticketing.service import _all_status_words, get_all_terminal_statuses

    targets, notes = {}, {}
    for source in sources:
        for field in CLOSE_FIELDS:
            value = source.get(field)
            if not present(value):
                continue
            word = value.strip().lower()
            if field == "status" or word in _all_status_words():
                targets[word] = field
                continue
            prefix = re.match(r"^([a-z_]+)[ \t]*(?:[:—–-]|[\r\n])", word)
            if prefix and prefix[1] in get_all_terminal_statuses():
                targets.setdefault(prefix[1], field)
            notes[value] = field
    if len(targets) > 1:
        names = ", ".join(targets.values())
        raise ValueError(
            f"Different closing statuses in {names}. Use one final status in status "
            "and put only the explanation in reason."
        )
    if len(notes) > 1:
        names = ", ".join(notes.values())
        raise ValueError(
            f"Different closing texts in {names}. Combine them in reason and "
            "use status for the final status."
        )
    return CloseIntent(next(iter(targets), None), next(iter(notes), None))


def closing_text(*sources):
    """Keep the original single-value service API for unambiguous calls."""
    intent = parse_close(*sources)
    if any(present(source.get("status")) for source in sources) or (intent.status and intent.note):
        return intent
    return intent.status or intent.note


def move_reason(status, reason, note, revisit_by):
    from stompy_ticketing.service import get_all_terminal_statuses

    if status in get_all_terminal_statuses():
        if present(revisit_by):
            raise ValueError(
                "Remove revisit_by for a final move. Only parked tickets have a review date."
            )
        if present(reason) or present(note):
            return parse_close(dict(status=status, reason=reason, note=note)).note or reason or note
    elif present(note):
        if status == "parked":
            raise ValueError("Use reason instead of note when moving to parked.")
        raise ValueError(
            'Remove note from this move. For commentary use action="append" with description.'
        )
    return reason or None
