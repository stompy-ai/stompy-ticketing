"""Ticket reference coercion and display-id formatting.

A ticket reference arrives as one of:
- int             → a ticket id in the CURRENT project (legacy form)
- "1311"          → digits-only string: same as int (clients that stringify
                    ints must not fall into the prefix parser — review #8)
- "STOMPY-1311"   → prefixed display id: globally unambiguous; the prefix
                    resolves to a project via the host-injected resolver.
                    Case-insensitive on input, canonical form is UPPER.
- a ticket URL    → the address a human was emailed (STOMPY-1929):
                    https://<stompy host>/dashboard/projects/<project>/tickets/<ref>
                    https://<stompy host>/@<handle>/<project>/t/<ref>
                    Scoped callers refuse conflicting explicit addresses.

Display ids are ``{PREFIX}-{seq}``. The underlying per-project SERIAL id is
unchanged — the prefix supplies global uniqueness, the seq stays small and
chronological within its project.
"""

import os
import re
from typing import Callable, Optional, Tuple, Union
from urllib.parse import parse_qs, unquote, urlsplit

# Prefix: starts with a letter, alnum, max 10 — mirrors the host-side CHECK
# constraint on project_metadata.ticket_prefix. Seq: plain digits.
TICKET_REF_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]{0,9})-([0-9]{1,9})$", re.ASCII)
_DIGITS_RE = re.compile(r"^[0-9]{1,9}$", re.ASCII)

# Id range parity across ALL input forms: SERIAL ids are >= 1, and the
# string forms cap at 9 digits — ints get the same bounds (review #3).
_MAX_TICKET_ID = 999_999_999


_DASHBOARD_PREFIX = "/dashboard/projects/"


class TicketRefError(ValueError):
    """A ticket reference that cannot be understood or resolved."""


class TicketProjectMismatch(TicketRefError):
    """The supplied ticket URL and explicit project name different addresses."""


def same_project(ref_project, project, resolve_schema_func):
    """Legacy callbacks return a physical schema, even after a rename."""
    if ref_project == project:
        return True
    if project is None or ref_project is None or resolve_schema_func is None:
        return False
    try:
        return resolve_schema_func(project) == ref_project
    except Exception:
        return False


def coerce_ticket_ref(
    value: Union[int, str, None],
    current_project: Optional[str],
    resolve_prefix_func: Optional[Callable[[str], Optional[str]]] = None,
    *,
    address: Optional[Callable[[str, Optional[str]], Optional[str]]] = None,
    scoped: Optional[Callable[[str, Optional[str]], Optional[str]]] = None,
) -> Tuple[Optional[str], Optional[int]]:
    """Normalize a ticket reference to ``(project, int_id)``.

    Returns ``(current_project, id)`` for int/digit forms — the passed
    project is ECHOED unchanged, so ``result_project != passed_project``
    holds exactly when a prefix resolved elsewhere (call sites rely on this
    to detect overrides). Prefixed forms return ``(resolved_project, id)``. ``(current_project, None)``
    when value is None (caller decides whether the id was required).

    Raises TicketRefError with an actionable message for unparseable refs and
    unknown prefixes — never silently mis-parses.
    """
    if value is None:
        return current_project, None
    # bool subclasses int: ticket_id=true would silently reference ticket 1
    # (review #1). Gate types explicitly so ALL garbage funnels through
    # TicketRefError, never AttributeError (review #2).
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise TicketRefError(
            f"Unrecognized ticket reference {value!r}. Use a numeric id "
            "(1311) or a prefixed id (STOMPY-1311)."
        )
    if isinstance(value, int):
        if not 1 <= value <= _MAX_TICKET_ID:
            raise TicketRefError(f"Ticket id {value} out of range (1..{_MAX_TICKET_ID}).")
        return current_project, value
    explicit = current_project
    ref = value.strip()
    url = _parse_ticket_url(ref)
    if url is not None:
        name, ref, owner = url
        current_project = (
            address(name, owner) if address else (f"{owner}/{name}" if owner else name)
        )
        if not current_project:
            raise TicketRefError("Ticket not found.")
        if (address or scoped) and explicit is not None and explicit != current_project:
            raise TicketProjectMismatch(
                f"Ticket URL names project '{current_project}' but project='{explicit}' was passed."
            )
    if _DIGITS_RE.match(ref):
        seq = int(ref)
        if seq < 1:
            raise TicketRefError(f"Ticket id {seq} out of range (1..{_MAX_TICKET_ID}).")
        return current_project, seq
    m = TICKET_REF_RE.match(ref)
    if not m:
        raise TicketRefError(
            f"Unrecognized ticket reference {value!r}. Use a numeric id "
            "(1311) or a prefixed id (STOMPY-1311)."
        )
    prefix, seq = m.group(1).upper(), int(m.group(2))
    if url is not None and seq < 1:
        raise TicketRefError(f"Ticket id {seq} out of range (1..{_MAX_TICKET_ID}).")
    if scoped is None and resolve_prefix_func is None:
        raise TicketRefError(
            f"Prefixed ticket ids ({prefix}-{seq}) are not supported by this "
            "host — pass a numeric id with the project parameter instead."
        )
    if scoped is not None:
        # A URL must not let a prefix steer an explicitly scoped request.
        project = scoped(prefix, current_project)
    else:
        project = resolve_prefix_func(prefix)
    if not project or (url is not None and current_project != project):
        raise TicketRefError(
            f"Unknown ticket prefix {prefix!r}. Check the id, or pass a "
            "numeric id with the project parameter."
        )
    return project, seq


def format_display_id(prefix: Optional[str], ticket_id: int) -> str:
    """``PREFIX-123`` when a prefix is known, else the plain numeric string.

    Prefix is upcased — canonical form is UPPER regardless of storage.
    """
    return f"{prefix.upper()}-{ticket_id}" if prefix else str(ticket_id)


def _segment(raw: str, *, decoded: bool = False) -> str:
    try:
        value = raw if decoded else unquote(raw, errors="strict")
    except UnicodeError as exc:
        raise TicketRefError("Invalid ticket URL encoding.") from exc
    if (
        not value
        or value != value.strip()
        or value in {".", ".."}
        or any(c in value for c in "/\\")
        or not value.isprintable()
        or (not decoded and re.search(r"%(?![a-fA-F0-9]{2})", raw))
    ):
        raise TicketRefError("Invalid ticket URL segment.")
    return value


def _parse_ticket_url(value: str) -> Optional[Tuple[str, str, Optional[str]]]:
    """Parse addresses only. The URL never selects a server or credentials."""
    if "://" not in value or not value.isprintable():
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
        configured = urlsplit(os.getenv("STOMPY_WEB_BASE_URL") or "https://www.stompy.ai")
        if parts.port == 0 or parts.username is not None:
            return None
    except ValueError as exc:
        raise TicketRefError("Invalid ticket URL.") from exc
    if (
        parts.scheme not in ("http", "https")
        or not host
        or not (
            host == "stompy.ai"
            or host.endswith(".stompy.ai")
            or host in ("localhost", "127.0.0.1", "::1")
            or host == configured.hostname
        )
    ):
        return None
    path = parts.path.removesuffix("/")
    if path.startswith(_DASHBOARD_PREFIX):
        segments = path[len(_DASHBOARD_PREFIX) :].split("/")
        if len(segments) != 3 or segments[1] != "tickets":
            raise TicketRefError("Expected a ticket link, not a context or project link.")
        owners = parse_qs(parts.query, keep_blank_values=True).get("home", [])
        if len(owners) > 1:
            raise TicketRefError("Ambiguous ticket owner.")
        owner = _segment(owners[0], decoded=True) if owners else None
        return _segment(segments[0]), _segment(segments[2]), owner
    segments = path.split("/")
    if len(segments) == 5 and path.startswith("/@") and segments[3] == "t":
        return _segment(segments[2]), _segment(segments[4]), _segment(segments[1][1:])
    return None
