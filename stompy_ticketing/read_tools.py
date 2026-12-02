"""Read-only MCP facade over the existing mixed ticket handler."""

from typing import Annotated, Any, Awaitable, Callable, Literal, Optional, Union

from pydantic import Field

from stompy_ticketing.arg_types import TagsArg
from stompy_ticketing.errors import mcp_error
from stompy_ticketing.list_scope import PageInteger


def register_ticket_read(
    mcp_instance: Any, ticket: Callable[..., Awaitable[str]], READ_ONLY: Any
) -> None:
    @mcp_instance.tool(title="Read Tickets", annotations=READ_ONLY)
    async def ticket_read(
        action: Literal['get', 'list', 'list_tags'],
        ticket_id: Annotated[Optional[Union[int, str]], Field(description='get: numeric ID, prefixed ID (PREFIX-123), or full ticket URL.')] = None,
        project: Optional[str] = None,
        type: Optional[Literal['task', 'bug', 'feature', 'decision']] = None,
        priority: Optional[Literal['urgent', 'high', 'medium', 'low', 'none']] = None,
        status: Optional[str] = None,
        assignee: Optional[str] = None,
        tags: Annotated[Optional[TagsArg], Field(description='A list of tags or a comma-separated string.')] = None,
        grep: Annotated[Optional[str], Field(description='List title fnmatch glob; max 200 characters.')] = None,
        limit: Annotated[Optional[PageInteger], Field(description='list: default 20, max 200; aggregate lists: 1-100 total tickets.')] = None,
        offset: Annotated[Optional[PageInteger], Field(description='List rows to skip per project; default 0.')] = None,
        include_archived: bool = False,
        fields: Annotated[Optional[Literal['card', 'full']], Field(description='list defaults to card previews; full includes bodies. get defaults to full; card excludes the body and adds description_chars.')] = None,
        projects: Annotated[Optional[list[str]], Field(description='list only: 1-20 explicit project names/addresses; cannot combine with project.')] = None,
        per_project_limit: Annotated[Optional[PageInteger], Field(description='Aggregate list: 1-100 rows per project; default 20.')] = None,
        project_offset: Annotated[Optional[PageInteger], Field(description="With project='*': discovery offset; omit for the first project page.")] = None,
    ) -> str:
        """Read tickets without mutations. Use get for one record, list for filtered
        pages, or list_tags for tag counts. Use ticket for writes. Pass project=.
        List aggregation is explicit: projects=[...] or project='*'. Grouped
        results preserve skipped projects and per-project counts. Omitted project
        keeps the existing session behavior. get/list_tags reject aggregate scope.
        """
        # The SDK enum is descriptive; this is the runtime dispatch boundary.
        if action not in ("get", "list", "list_tags"):
            return mcp_error(
                "READ_ONLY_ACTION",
                "ticket_read accepts get, list or list_tags only; use ticket for writes",
            )
        scope = {key: value for key, value in (
            ("projects", projects), ("per_project_limit", per_project_limit),
            ("project_offset", project_offset),
        ) if value is not None}
        return await ticket(
            action=action,
            ticket_id=ticket_id,
            project=project,
            type=type,
            priority=priority,
            status=status,
            assignee=assignee,
            tags=tags,
            grep=grep,
            limit=limit,
            offset=offset,
            include_archived=include_archived,
            fields=fields,
            **scope,
        )
