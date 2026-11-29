"""The optional host selector must preserve the exact legacy singular answer."""

from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from fastapi import APIRouter
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.models import SearchResult
from stompy_ticketing.plugin import register_plugin
from stompy_ticketing.service import TicketService
from tests.test_service import _make_ticket_row, _mock_conn_and_cursor
from tests.tool_response import parse_tool_response


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["tools", "plugin"])
@pytest.mark.parametrize("scenario", ["card", "full", "regex", "missing", "unavailable"])
async def test_explicit_host_decline_keeps_singular_wire_and_access_byte_identical(monkeypatch, entry, scenario):
    callback = Mock(return_value=None)
    outputs, observations = [], []
    for hook in (None, callback):
        manager = FastMCP("3913-wire")
        conn, _ = _mock_conn_and_cursor()
        resolve = Mock(side_effect=lambda p: p or "wrong_session")
        denial = ('{"error":"INVALID_PROJECT","message":"Project not found"}' if scenario == "missing"
                  else '{"error":"PROJECT_UNAVAILABLE","message":"Retry shortly"}' if scenario == "unavailable" else None)
        check = Mock(return_value=denial)
        acquire = Mock()
        schema = Mock(return_value="physical")
        prefix = Mock(return_value="ORIGINAL")
        def result(*args, **kwargs):
            row = TicketService()._row_to_response(_make_ticket_row(title="needle", description="body-only-match"))
            return SearchResult(tickets=[row if kwargs["fields"] == "full" else TicketService.to_card(row)], total=1, query="needle")
        query = Mock(side_effect=result)
        monkeypatch.setattr(TicketService, "search_tickets", query)
        @contextmanager
        def connection(project=None, *, require_write=True):
            acquire(project, require_write=require_write)
            yield conn
        kwargs = dict(mcp_instance=manager, get_db_func=connection, get_project_func=resolve,
                      check_project_func=check, resolve_schema_func=schema, get_prefix_func=prefix)
        if hook is not None:
            kwargs["search_tickets_func"] = hook
        if entry == "plugin":
            kwargs["api_router"] = APIRouter()
        (register_plugin if entry == "plugin" else register_ticketing_tools)(**kwargs)
        arguments = {"project": "explicit-project", "query": "needle"}
        if scenario == "full": arguments["fields"] = "full"
        if scenario == "regex": arguments["regex"] = "body-only-match"
        outputs.append(await manager._tool_manager.call_tool("ticket_search", arguments))
        observations.append((resolve.call_args_list, check.call_args_list, acquire.call_args_list,
                             schema.call_args_list, prefix.call_args_list,
                             [(call.args[1:], call.kwargs) for call in query.call_args_list]))
        if denial:
            acquire.assert_not_called()
            assert parse_tool_response(outputs[-1])["error"] in {"INVALID_PROJECT", "PROJECT_UNAVAILABLE"}
        else:
            acquire.assert_called_once_with("explicit-project", require_write=False)
            assert parse_tool_response(outputs[-1])["tickets"][0]["display_id"] == "ORIGINAL-1"
    assert outputs[0] == outputs[1]
    assert observations[0] == observations[1]
    callback.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [{}, {"project": "*"}, {"projects": ["alpha"]}], ids=["omitted", "wildcard", "projects"])
async def test_host_decline_cannot_narrow_an_aggregate_to_a_session(selector):
    manager = FastMCP("3913-no-narrowing")
    legacy = Mock(side_effect=AssertionError("aggregate fell back to a session"))
    register_ticketing_tools(manager, legacy, legacy, legacy, search_tickets_func=lambda **kw: None)
    payload = parse_tool_response(await manager._tool_manager.call_tool("ticket_search", {"query": "needle", **selector}))
    assert payload["error"] == "SEARCH_FAILED" and "declined" in payload["message"]
    legacy.assert_not_called()
