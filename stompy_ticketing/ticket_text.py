"""One vocabulary for text on ticket actions. Never echo a submitted value."""

import re
from contextvars import ContextVar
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


# The host and plugin both mount ticket_write_query on ticket writes.
# Its request scope covers validation and service errors, including batch items.
REST_WRITE = ContextVar("ticket_rest_write", default=False)
REST_TICKET = "/projects/{p}/tickets/{id}"
REST_COMMENT = (
    f"For commentary, PATCH {REST_TICKET} with description set to the stored description "
    f"plus your new text. For a closing note, POST {REST_TICKET}/close with reason."
)
REST_PARK = (
    f'POST {REST_TICKET}/move with status="parked", reason and optional revisit_by (YYYY-MM-DD).'
)


def rest_hint(hints, metadata, unused):
    if metadata:
        hints.append(
            f'PATCH {REST_TICKET} with {", ".join(sorted(metadata))} to update the ticket.'
        )
    if "status" in unused:
        hints.append(f"POST {REST_TICKET}/move with status on an existing ticket.")
    if "revisit_by" in unused:
        hints.append(REST_PARK)
    if "resolution" in unused:
        hints.append(f"POST {REST_TICKET}/close with status for the final status.")
    if set(unused) - metadata - {"status", "revisit_by"}:
        hints.append(REST_COMMENT)
    return " ".join(hints)


def field_hint(action, unused):
    hints = []
    metadata = METADATA_FIELDS.intersection(unused)
    if "assignee" in metadata and action in {"claim", "release"}:
        hints.append("A claim always assigns the lease to the calling account.")
    if REST_WRITE.get():
        return rest_hint(hints, metadata, unused)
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
    word: str | None = None

    def for_type(self, ticket_type):
        """Map outcome words only after the row's type is known."""
        if self.status:
            return self.status, self.note
        target = note_target(self.word or self.note, ticket_type)
        note = self.note
        if self.word and self.word != note and self.word.strip().lower() != target:
            note = self.word if not note else f"{self.word}\n{note}"
        return target, note


# The same vocabulary applies to standalone outcomes and sentence prefixes.
# A dash in "shipped-to-customer" is part of the word.
_WORD = (
    r"(?P<positive>done|resolved|fixed|shipped|completed|decided)"
    r"|(?P<defer>deferred)"
    r"|(?P<negative>cancelled|canceled|rejected|declined|duplicate|not a bug|"
    r"(?:won['’]?t|will[ _-]+not)[ _-]*(?:fix|do))"
)
_BARE = re.compile(rf"(?:{_WORD})[.!:]*", re.IGNORECASE)
_PREFIX = re.compile(
    rf"(?:{_WORD})[*_]*(?:[ \t]*[:.,\r\n]|[ \t]+[-–—]|[-–—]\s|[ \t]+(?:because|since|as)\b)",
    re.IGNORECASE,
)
_EXPLAINED = re.compile(
    r"(?:duplicate|cancelled|canceled|rejected|declined)[*_]*\s+(?:of|by|door|van)\s+\S",
    re.IGNORECASE,
)
_NEGATIVE = {"task": "cancelled", "bug": "wont_fix", "feature": "rejected", "decision": "decided"}


def note_target(note, ticket_type):
    from stompy_ticketing.service import POSITIVE_TERMINALS

    text = (note or "").strip().lstrip("#*_ \t").rstrip("*_")
    if _EXPLAINED.match(text):
        return _NEGATIVE[ticket_type]
    match = _BARE.fullmatch(text) or _PREFIX.match(text)
    if not match:
        return None
    if match["positive"]:
        return POSITIVE_TERMINALS[ticket_type]
    if match["defer"]:
        return "deferred"
    return _NEGATIVE[ticket_type]


def parse_close(*sources):
    """Separate status from prose. Leave type checks to each locked ticket."""
    from stompy_ticketing.service import _all_status_words

    targets, words, notes = {}, {}, {}
    # An explicit status makes reason/note literal, including the very word
    # that caused a refusal. This lets a caller follow the correction once.
    for field in CLOSE_FIELDS:
        for source in sources:
            value = source.get(field)
            if not present(value):
                continue
            word = value.strip().lower()
            if field == "status":
                targets[word] = field
            elif field in {"reason", "note"} and (targets or "resolution" in words.values()):
                notes[value] = field
            elif _BARE.fullmatch(word):
                words[value] = field
            elif word in _all_status_words():
                targets[word] = field
            else:
                notes[value] = field
    if len(words) > 1 or (targets and words):
        for value, field in words.items():
            targets.setdefault(value.strip().lower(), field)
        words.clear()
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
    return CloseIntent(next(iter(targets), None), next(iter(notes), None), next(iter(words), None))


def closing_text(*sources):
    """Keep the original single-value service API for unambiguous calls."""
    intent = parse_close(*sources)
    if intent.status or (intent.word and intent.note):
        return intent
    return intent.word or intent.note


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
        if REST_WRITE.get():
            hint = REST_PARK if status == "parked" else REST_COMMENT
            raise ValueError(f"Remove note from this move. {hint}")
        if status == "parked":
            raise ValueError("Use reason instead of note when moving to parked.")
        raise ValueError(
            'Remove note from this move. For commentary use action="append" with description.'
        )
    return reason or None
