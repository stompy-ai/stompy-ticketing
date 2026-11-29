"""The optional host bridge must leave singular list queries and bytes alone."""

from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from fastapi import APIRouter
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.models import TicketListResponse
from stompy_ticketing.plugin import register_plugin
from stompy_ticketing.service import TicketService
from tests.fixtures_3874_list_scope import invoke, no_legacy, registered as _registered
from tests.test_service import _make_ticket_row, _mock_conn_and_cursor
from tests.tool_response import parse_tool_response

registered = _registered


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [{"projects": ["p"]}, {"project": "*"}], ids=["projects", "wildcard"])
async def test_hostless_scope_refuses_without_session_fallback(registered, selector):
    # Register an older host with the same poisoned legacy accessors.
    manager = FastMCP("3874-hostless")
    entry = register_plugin if registered.entry_name == "plugin" else register_ticketing_tools
    kwargs = {"api_router": APIRouter()} if registered.entry_name == "plugin" else {}
    entry(
        mcp_instance=manager,
        get_db_func=registered.spies["db"],
        check_project_func=registered.spies["check"],
        get_project_func=registered.spies["resolve"],
        **kwargs,
    )
    registered.manager = manager
    result = await invoke(registered, **selector)
    assert result["error"] == "LIST_FAILED" and "does not support" in result["message"]
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_name", ["tools", "plugin"])
@pytest.mark.parametrize("tool", ["ticket", "ticket_read"])
@pytest.mark.parametrize("scenario", ["omitted", "card", "full", "missing", "unavailable"])
async def test_control_legacy_singular_bytes_queries_and_session_are_unchanged(
    monkeypatch,
    entry_name,
    tool,
    scenario,
):
    import inspect

    outputs, observations = [], []
    callback = Mock(side_effect=AssertionError("singular call reached aggregate host"))
    for hook in (None, callback):
        manager = FastMCP("3874-legacy")
        conn, _ = _mock_conn_and_cursor()
        resolve = Mock(side_effect=lambda p: p or "session_project")
        denial = (
            '{"error":"INVALID_PROJECT","message":"Project not found"}'
            if scenario == "missing"
            else '{"error":"PROJECT_UNAVAILABLE","message":"Retry shortly"}' if scenario == "unavailable" else None
        )
        check, acquire = Mock(return_value=denial), Mock()
        schema, prefix = Mock(return_value="physical"), Mock(return_value="ORIGINAL")

        def result(*args, **kwargs):
            row = TicketService()._row_to_response(_make_ticket_row(title="auth", description="body"))
            return TicketListResponse(
                tickets=[row if kwargs["fields"] == "full" else TicketService.to_card(row)],
                total=1,
                by_status={"backlog": 1},
                by_type={"task": 1},
            )

        query = Mock(side_effect=result)
        monkeypatch.setattr(TicketService, "list_tickets", query)

        @contextmanager
        def connection(project=None, *, require_write=True):
            acquire(project, require_write=require_write)
            yield conn

        kwargs = dict(
            mcp_instance=manager,
            get_db_func=connection,
            get_project_func=resolve,
            check_project_func=check,
            resolve_schema_func=schema,
            get_prefix_func=prefix,
        )
        entry = register_plugin if entry_name == "plugin" else register_ticketing_tools
        if hook is not None and "list_tickets_func" in inspect.signature(entry).parameters:
            kwargs["list_tickets_func"] = hook
        if entry_name == "plugin":
            kwargs["api_router"] = APIRouter()
        entry(**kwargs)
        arguments = dict(
            action="list",
            type="task",
            priority="high",
            status="backlog",
            assignee="Astra",
            tags=["beta"],
            grep="auth*",
            limit=150,
            offset=3,
            include_archived=True,
            fields="full" if scenario == "full" else "card",
        )
        if scenario != "omitted":
            arguments["project"] = "explicit"
        outputs.append(await manager._tool_manager.call_tool(tool, arguments))
        observations.append(
            (
                resolve.call_args_list,
                check.call_args_list,
                acquire.call_args_list,
                schema.call_args_list,
                prefix.call_args_list,
                [(c.args[1:], c.kwargs) for c in query.call_args_list],
            )
        )
        if denial:
            assert parse_tool_response(outputs[-1])["error"] in {"INVALID_PROJECT", "PROJECT_UNAVAILABLE"}
            query.assert_not_called()
            acquire.assert_not_called()
        else:
            acquire.assert_called_once_with(arguments.get("project"), require_write=False)
            assert parse_tool_response(outputs[-1])["tickets"][0]["display_id"] == "ORIGINAL-1"
            filters = query.call_args.args[2]
            assert filters.limit == 150 and filters.offset == 3 and filters.grep == "auth*"
    assert outputs[0] == outputs[1]
    assert observations[0] == observations[1]
    callback.assert_not_called()
