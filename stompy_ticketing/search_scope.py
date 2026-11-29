"""One bounded input contract for the host's cross-project ticket reader."""

from typing import Any, Callable, Optional

from stompy_ticketing.errors import mcp_error
from stompy_ticketing.response_encoding import toon_encode

MAX_PROJECTS = 20
MAX_RESULTS = 100
MAX_OFFSET = 2_147_483_647
MAX_SELECTOR_LENGTH = 1024


def scope_refusal(project: Optional[str], projects: Optional[list[str]],
                  limit: int, per_project_limit: int, project_offset: int) -> Optional[str]:
    """Refuse malformed selectors before discovery, routing or a connection."""
    if project is not None and projects is not None:
        return "Pass project or projects, not both."
    names = [project] if project is not None else projects
    if projects is not None and (not isinstance(projects, list) or not 1 <= len(projects) <= MAX_PROJECTS):
        return f"projects must contain between 1 and {MAX_PROJECTS} project names."
    if names is not None and any(
        not isinstance(name, str) or not name.strip() or "\x00" in name or len(name) > MAX_SELECTOR_LENGTH
        for name in names
    ):
        return f"Each project must be a nonblank name/address up to {MAX_SELECTOR_LENGTH} characters."
    for label, value in (("limit", limit), ("per_project_limit", per_project_limit)):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RESULTS:
            return f"{label} must be between 1 and {MAX_RESULTS}."
    if isinstance(project_offset, bool) or not isinstance(project_offset, int) or not 0 <= project_offset <= MAX_OFFSET:
        return f"project_offset must be between 0 and {MAX_OFFSET}."
    if project_offset and (projects is not None or project not in (None, "*")):
        return "project_offset pages implicit all-project searches only."
    return None


def needs_scope_host(project: Optional[str], projects: Optional[list[str]],
                     per_project_limit: int, project_offset: int) -> bool:
    return projects is not None or project == "*" or per_project_limit != 20 or project_offset != 0


def shared_search(callback: Callable[..., Optional[dict[str, Any]]], *, query: str,
                  project: Optional[str], projects: Optional[list[str]],
                  type_filter: Optional[str], status_filter: Optional[str], limit: int,
                  per_project_limit: int, project_offset: int, include_archived: bool,
                  regex: str, fields: Optional[str]) -> Optional[str]:
    refusal = scope_refusal(project, projects, limit, per_project_limit, project_offset)
    if refusal is not None:
        return mcp_error("INVALID_ARGUMENT", refusal)
    payload = callback(query=query, project=project, projects=projects,
                       type_filter=type_filter, status_filter=status_filter, limit=limit,
                       per_project_limit=per_project_limit, project_offset=project_offset,
                       include_archived=include_archived, regex=regex, fields=fields or "card")
    if payload is None:
        # Only the unchanged singular scope can delegate to the legacy body.
        # An aggregate refusal must never become a session-narrowed answer.
        if project not in (None, "*") and projects is None and not needs_scope_host(project, projects, per_project_limit, project_offset):
            return None
        return mcp_error("SEARCH_FAILED", "The host declined this search scope; no session fallback was used.")
    # The host already shaped each group's canonical prefix and address. The
    # legacy single-project presenter would overwrite those with one context.
    return toon_encode(payload)
