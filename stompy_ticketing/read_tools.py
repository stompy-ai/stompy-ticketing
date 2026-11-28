"""Read-only MCP facade over the existing mixed ticket handler."""

from typing import Annotated, Any, Awaitable, Callable, Literal, Optional, Union

from stompy_ticketing.arg_types import TagsArg
from stompy_ticketing.errors import mcp_error


def register_ticket_read(
    mcp_instance: Any, ticket: Callable[..., Awaitable[str]], READ_ONLY: Any
) -> None:
    @mcp_instance.tool(title="Read Tickets", annotations=READ_ONLY)
    async def ticket_read(
        action: Annotated[Literal["get", "list", "list_tags"], "Read operation"],
        ticket_id: Annotated[
            Optional[Union[int, str]], "get: numeric, prefixed ID or ticket URL"
        ] = None,
        project: Annotated[Optional[str], "Project name"] = None,
        type: Annotated[
            Optional[Literal["task", "bug", "feature", "decision"]], "List type filter"
        ] = None,
        priority: Annotated[
            Optional[Literal["urgent", "high", "medium", "low", "none"]],
            "List priority filter",
        ] = None,
        status: Annotated[Optional[str], "List status filter"] = None,
        assignee: Annotated[Optional[str], "List assignee filter"] = None,
        tags: Annotated[
            Optional[TagsArg], "List tags as a list or comma-separated string"
        ] = None,
        grep: Annotated[Optional[str], "List title glob (max 200 characters)"] = None,
        limit: Annotated[Optional[int], "List page size (default 20, max 200)"] = None,
        offset: Annotated[Optional[int], "List pagination offset"] = None,
        include_archived: Annotated[bool, "Include archived tickets"] = False,
        fields: Annotated[
            Optional[Literal["card", "full"]],
            "get/list projection; existing defaults apply",
        ] = None,
    ) -> str:
        """Read tickets without mutations. Use get for one record, list for filtered
        pages, or list_tags for tag counts. Use ticket for writes. Pass project=.
        """
        # The SDK enum is descriptive; this is the runtime dispatch boundary.
        if action not in ("get", "list", "list_tags"):
            return mcp_error(
                "READ_ONLY_ACTION",
                "ticket_read accepts get, list or list_tags only; use ticket for writes",
            )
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
        )
