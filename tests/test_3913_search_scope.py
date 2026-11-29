"""The real registered search tool dispatches raw scopes before session fallback."""

import copy
import inspect
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.plugin import register_plugin
from tests.test_service import _mock_conn_and_cursor
from tests.tool_response import parse_tool_response

PAYLOAD = {
    "query": "needle",
    "total": 2,
    "limit": 20,
    "per_project_limit": 20,
    "projects": [
        {"project": "alpha", "tickets": [{"id": 7, "title": "A", "display_id": "A-7"}],
         "total": 1, "has_more": False, "url_template": "https://example.invalid/alpha/{id}"},
        {"project": "beta", "tickets": [{"id": 7, "title": "B", "display_id": "B-7"}],
         "total": 1, "has_more": False, "url_template": "https://example.invalid/beta/{id}"},
    ],
    "skipped_projects": [],
    "partial": False,
    "has_more_projects": False,
    "next_project_offset": None,
}


@pytest.fixture(params=["plugin", "tools"])
def registered(request: pytest.FixtureRequest) -> SimpleNamespace:
    manager = FastMCP("3913-search-scope")
    callback = Mock(side_effect=lambda **_: copy.deepcopy(PAYLOAD))
    # These spies fail closed if the new path accidentally selects a session.
    resolve = Mock(return_value="session_should_not_select_search")
    check = Mock(return_value='{"error":"INVALID_PROJECT"}')
    connection, _ = _mock_conn_and_cursor()
    db = Mock(return_value=connection)
    prefix = Mock(return_value="WRONG")
    schema = Mock(return_value="wrong_schema")
    entry = register_plugin if request.param == "plugin" else register_ticketing_tools
    kwargs = dict(mcp_instance=manager, get_db_func=db, check_project_func=check,
                  get_project_func=resolve, get_prefix_func=prefix, resolve_schema_func=schema)
    if request.param == "plugin":
        from fastapi import APIRouter
        kwargs["api_router"] = APIRouter()
    # On unmodified main exercise its actual refusal, not a TypeError at setup.
    if "search_tickets_func" in inspect.signature(entry).parameters:
        kwargs["search_tickets_func"] = callback
    entry(**kwargs)
    return SimpleNamespace(manager=manager, callback=callback, resolve=resolve,
                           check=check, db=db, prefix=prefix, schema=schema)


async def invoke(case: SimpleNamespace, **arguments: object) -> dict:
    raw = await case.manager._tool_manager.call_tool("ticket_search", {"query": "needle", **arguments})
    return parse_tool_response(raw)


def no_legacy_calls(case: SimpleNamespace) -> None:
    for spy in (case.resolve, case.check, case.db, case.prefix, case.schema):
        spy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [{}, {"project": "*"}, {"projects": ["alpha", "@owner/beta"]},
                                      {"project": "former-alpha"}],
                         ids=["omitted", "wildcard", "projects", "singular"])
async def test_raw_scope_reaches_shared_host_before_any_session_or_database(registered: SimpleNamespace, selector: dict) -> None:
    result = await invoke(registered, **selector)
    assert result == PAYLOAD
    registered.callback.assert_called_once_with(
        query="needle", project=selector.get("project"), projects=selector.get("projects"),
        type_filter=None, status_filter=None, limit=20, per_project_limit=20,
        project_offset=0, include_archived=False, regex="", fields="card",
    )
    no_legacy_calls(registered)


@pytest.mark.asyncio
async def test_all_filters_and_paging_reach_shared_host_unchanged(registered: SimpleNamespace) -> None:
    result = await invoke(registered, projects=["@owner/alpha"], type="bug", status="parked",
                          limit=6, per_project_limit=3, project_offset=0,
                          include_archived=True, regex="needle.*body", fields="full")
    assert result == PAYLOAD
    registered.callback.assert_called_once_with(
        query="needle", project=None, projects=["@owner/alpha"], type_filter="bug",
        status_filter="parked", limit=6, per_project_limit=3, project_offset=0,
        include_archived=True, regex="needle.*body", fields="full",
    )
    no_legacy_calls(registered)


@pytest.mark.asyncio
async def test_implicit_project_page_reaches_host_without_session_binding(registered: SimpleNamespace) -> None:
    assert await invoke(registered, project_offset=20) == PAYLOAD
    assert registered.callback.call_args.kwargs["project_offset"] == 20
    no_legacy_calls(registered)


@pytest.mark.asyncio
async def test_partial_refusal_and_empty_groups_are_not_rewritten_or_discarded(registered: SimpleNamespace) -> None:
    payload = copy.deepcopy(PAYLOAD)
    payload["projects"][1]["tickets"] = []
    payload["projects"][1]["total"] = 0
    payload["skipped_projects"] = [{"project": "requested-private", "code": "PROJECT_NOT_FOUND",
                                    "message": "Project 'requested-private' not found"}]
    payload["partial"] = True
    payload["total"] = 1
    registered.callback.side_effect = lambda **_: copy.deepcopy(payload)
    assert await invoke(registered) == payload
    no_legacy_calls(registered)


@pytest.mark.asyncio
async def test_host_answer_never_inherits_an_unrelated_display_prefix(registered: SimpleNamespace) -> None:
    from stompy_ticketing.mcp_tools import _bind_display, _unbind_display
    token = _bind_display("unrelated", "WRONG")
    try:
        assert await invoke(registered) == PAYLOAD
    finally:
        _unbind_display(token)
    no_legacy_calls(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"project": "alpha", "projects": ["beta"]}, {"project": "*", "projects": ["alpha"]},
    {"projects": []}, {"projects": ["p"] * 21}, {"projects": [" "]},
    {"project": ""}, {"project": " \t"}, {"projects": ["alpha"], "project_offset": 20},
    {"limit": 0}, {"limit": 101}, {"per_project_limit": 0}, {"per_project_limit": 101},
    {"project_offset": -1}, {"project_offset": 2_147_483_648},
], ids=["mixed", "mixed-wildcard", "empty", "project-cap", "blank-member", "blank-single",
        "whitespace-single", "explicit-offset", "zero-total", "total-cap", "zero-per-project",
        "per-project-cap", "negative-offset", "offset-cap"])
async def test_bad_selector_refuses_before_callback_or_legacy_io(registered: SimpleNamespace, arguments: dict) -> None:
    result = await invoke(registered, **arguments)
    assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy_calls(registered)


@pytest.mark.asyncio
async def test_schema_describes_optional_scope_and_bounded_paging(registered: SimpleNamespace) -> None:
    tool = next(t for t in await registered.manager.list_tools() if t.name == "ticket_search")
    schema = tool.inputSchema
    assert schema["required"] == ["query"]
    assert {"project", "projects", "per_project_limit", "project_offset"} <= schema["properties"].keys()
    assert "every project" in tool.description.lower()
    assert "skipped" in tool.description.lower() and "per-project" in tool.description.lower()
    assert tool.annotations.readOnlyHint is True and tool.annotations.destructiveHint is False


def test_search_body_remains_synchronous_inside_the_coroutine(registered: SimpleNamespace) -> None:
    fn = registered.manager._tool_manager.get_tool("ticket_search").fn
    coroutine = fn(query="needle")
    with pytest.raises(StopIteration) as done:
        coroutine.send(None)
    assert parse_tool_response(done.value.value) == PAYLOAD
    no_legacy_calls(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_name", ["plugin", "tools"])
@pytest.mark.parametrize("arguments", [{"projects": ["alpha"]}, {"project": "*"},
                                       {"per_project_limit": 3}, {"project_offset": 20}],
                         ids=["projects", "wildcard", "per-project-limit", "project-page"])
async def test_older_host_refuses_unsupported_scope_before_using_a_session(
    monkeypatch: pytest.MonkeyPatch, entry_name: str, arguments: dict,
) -> None:
    from stompy_ticketing.models import SearchResult
    from stompy_ticketing.service import TicketService

    conn, _ = _mock_conn_and_cursor()
    acquired = Mock()
    query = Mock(return_value=SearchResult(tickets=[], total=0, query="needle"))
    monkeypatch.setattr(TicketService, "search_tickets", query)

    @contextmanager
    def connection(project: str | None = None, *, require_write: bool = True):
        acquired(project, require_write=require_write)
        yield conn

    manager = FastMCP("3913-older-host")
    resolve = Mock(return_value="session_project")
    check = Mock(return_value=None)
    kwargs = dict(mcp_instance=manager, get_db_func=connection,
                  get_project_func=resolve, check_project_func=check)
    if entry_name == "plugin":
        from fastapi import APIRouter
        kwargs["api_router"] = APIRouter()
    (register_plugin if entry_name == "plugin" else register_ticketing_tools)(**kwargs)
    result = parse_tool_response(await manager._tool_manager.call_tool(
        "ticket_search", {"query": "needle", **arguments}))
    assert result["error"] == "SEARCH_FAILED" and "does not support multi-project" in result["message"]
    for spy in (resolve, check, acquired, query):
        spy.assert_not_called()
