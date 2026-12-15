"""The real SDK advertises safe reads; the read facade cannot dispatch a write."""

from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import Mock, call

import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.models import TicketListResponse, TicketResponse
from stompy_ticketing.service import TicketService
from tests.tool_response import parse_tool_response

FIXED_TIME = 1700000000.0
POLICIES = {
    "ticket": False,
    "ticket_link": False,
    "ticket_board": True,
    "ticket_search": True,
    "ticket_read": True,
}
WRITES = (
    "delete",
    "append",
    "archive",
    "batch_archive",
    "batch_close",
    "batch_move",
    "claim",
    "claim_next",
    "close",
    "create",
    "move",
    "release",
    "unarchive",
    "update",
)


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    mcp = FastMCP("3938-annotation-oracle")
    row = TicketResponse(
        id=9,
        title="3938 stored ticket",
        description="unchanged shared reader",
        type="task",
        status="backlog",
        priority="medium",
        created_at=FIXED_TIME,
        updated_at=FIXED_TIME,
    )
    get = Mock(return_value=row)
    listed = Mock(return_value=TicketListResponse(tickets=[row], total=1))
    tags = Mock(return_value=[{"tag": "3938", "count": 1}])
    for name, method in (
        ("get_ticket", get),
        ("list_tickets", listed),
        ("list_tags", tags),
    ):
        monkeypatch.setattr(TicketService, name, method)
    db = Mock()
    # Mock the connection context without bypassing the actual tool dispatcher.
    from unittest.mock import MagicMock

    db.return_value = MagicMock()
    check = Mock(return_value=None)
    register_ticketing_tools(
        mcp_instance=mcp,
        get_db_func=db,
        check_project_func=check,
        get_project_func=lambda project: project or "demo",
        resolve_schema_func=lambda project: "physical_3938",
    )
    return SimpleNamespace(
        mcp=mcp, db=db, check=check, get=get, listed=listed, tags=tags
    )


def body(case: SimpleNamespace, name: str) -> Callable[..., Any]:
    tool = case.mcp._tool_manager.get_tool(name)
    assert tool is not None, f"missing registered {name}"
    return tool.fn


@pytest.mark.asyncio
@pytest.mark.parametrize("name,read_only", list(POLICIES.items()))
async def test_tools_list_declares_each_reviewed_policy(
    registered: SimpleNamespace, name: str, read_only: bool
) -> None:
    tools = {tool.name: tool for tool in await registered.mcp.list_tools()}
    assert name in tools, name
    tool = tools[name]
    assert tool.title and tool.annotations is not None, tool
    assert tool.annotations.readOnlyHint is read_only
    assert tool.annotations.destructiveHint is (name == "ticket")


@pytest.mark.asyncio
async def test_read_schema_exposes_only_the_three_compatible_read_actions(
    registered: SimpleNamespace,
) -> None:
    tools = {tool.name: tool for tool in await registered.mcp.list_tools()}
    assert "ticket_read" in tools
    schema = tools["ticket_read"].inputSchema
    assert set(schema["properties"]["action"]["enum"]) == {"get", "list", "list_tags"}
    assert {
        "title",
        "description",
        "confirm",
        "resolution",
        "ticket_ids",
        "dry_run",
    }.isdisjoint(schema["properties"])
    assert "ticket_read" in tools["ticket"].description
    assert set(tools["ticket"].inputSchema["properties"]["action"]["enum"]) == {
        "get",
        "list",
        "list_tags",
        "create",
        "update",
        "append",
        "move",
        "close",
        "archive",
        "batch_archive",
        "unarchive",
        "batch_move",
        "batch_close",
        "claim",
        "release",
        "claim_next",
        "delete",
        "history",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,fields",
    [
        ("get", None),
        ("get", "card"),
        ("list", None),
        ("list", "full"),
        ("list_tags", None),
    ],
)
async def test_new_reader_uses_the_same_read_handlers_and_shape(
    registered: SimpleNamespace, action: str, fields: str | None
) -> None:
    arguments = {"action": action, "project": "demo", "fields": fields}
    if action == "get":
        arguments["ticket_id"] = 9
    if action == "list":
        arguments.update(limit=7, offset=2, tags=["3938"], grep="3938*")
    # Exercise SDK argument normalization (including list-form TagsArg) on
    # both doors into the shared handler, rather than bypassing it here.
    legacy = await registered.mcp._tool_manager.call_tool("ticket", arguments)
    read = await registered.mcp._tool_manager.call_tool("ticket_read", arguments)
    assert read == legacy
    parsed = parse_tool_response(read)
    assert not parsed.get("error"), parsed
    assert registered.db.call_args_list == [call("demo", require_write=False)] * 2
    method = {
        "get": registered.get,
        "list": registered.listed,
        "list_tags": registered.tags,
    }[action]
    assert method.call_count == 2
    assert method.call_args_list[0] == method.call_args_list[1]
    if action == "get":
        assert parsed["id"] == 9 and parsed["title"] == "3938 stored ticket"
    elif action == "list":
        assert parsed["total"] == 1 and parsed["tickets"][0]["id"] == 9
    else:
        assert parsed["total"] == 1 and parsed["tags"][0]["tag"] == "3938"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", WRITES)
async def test_read_facade_refuses_every_mutator_before_project_or_database(
    registered: SimpleNamespace, action: str
) -> None:
    # Call the registered body directly too: Literal's SDK validation is not
    # the security boundary preventing the mixed handler from writing.
    result = parse_tool_response(
        await body(registered, "ticket_read")(action=action, project="demo")
    )
    assert result.get("error") == "READ_ONLY_ACTION", result
    registered.check.assert_not_called()
    registered.db.assert_not_called()


def test_host_supplied_annotation_objects_are_used_without_copying() -> None:
    read_only, write, destructive = object(), object(), object()
    policies = {}

    class Recorder:
        def tool(self, **kwargs: Any) -> Callable:
            def register(fn: Callable) -> Callable:
                policies[fn.__name__] = kwargs.get("annotations")
                return fn

            return register

    register_ticketing_tools(
        mcp_instance=Recorder(),
        get_db_func=Mock(),
        check_project_func=Mock(),
        get_project_func=Mock(),
        read_only_annotations=read_only,
        write_annotations=write,
        destructive_annotations=destructive,
    )
    assert set(policies) == set(POLICIES)
    assert all(
        policies[name] is (read_only if is_read else destructive if name == "ticket" else write)
        for name, is_read in POLICIES.items()
    )


@pytest.mark.asyncio
async def test_control_legacy_reader_still_uses_its_read_connection(
    registered: SimpleNamespace,
) -> None:
    result = parse_tool_response(
        await body(registered, "ticket")(action="get", project="demo", ticket_id=9)
    )
    assert result["id"] == 9 and result["description"] == "unchanged shared reader"
    registered.db.assert_called_once_with("demo", require_write=False)


@pytest.mark.asyncio
async def test_control_legacy_mutator_still_requests_write_admission(
    registered: SimpleNamespace,
) -> None:
    result = parse_tool_response(
        await body(registered, "ticket")(action="update", project="demo", ticket_id=9)
    )
    assert result.get("error") == "NOTHING_TO_UPDATE", result
    registered.db.assert_called_once_with("demo", require_write=True)
