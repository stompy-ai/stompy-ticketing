"""Fresh deterministic host responses and the actual registered MCP entry points."""

import copy
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import APIRouter
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.plugin import register_plugin
from tests.tool_response import parse_tool_response


def grouped_payload():
    return {
        "total": 2,
        "limit": 20,
        "per_project_limit": 20,
        "projects": [
            {
                "project": "alpha",
                "address": "@one/alpha",
                "prefix": "A",
                "tickets": [{"id": 7, "title": "A", "display_id": "A-7"}],
                "url_template": "https://example.invalid/@one/alpha/t/A-{id}",
                "total": 1,
                "match_total": 4,
                "by_status": {"parked": 4},
                "by_type": {"bug": 4},
                "offset": 3,
                "next_offset": 4,
                "has_more": True,
            },
            {
                "project": "alpha",
                "address": "@two/alpha",
                "prefix": "B",
                "tickets": [{"id": 7, "title": "B", "display_id": "B-7"}],
                "url_template": "https://example.invalid/@two/alpha/t/B-{id}",
                "total": 1,
                "match_total": 1,
                "by_status": {"backlog": 1},
                "by_type": {"task": 1},
                "offset": 0,
                "next_offset": None,
                "has_more": False,
            },
            {
                "project": "empty",
                "address": "@one/empty",
                "prefix": "E",
                "tickets": [],
                "total": 0,
                "match_total": 0,
                "by_status": {},
                "by_type": {},
                "offset": 0,
                "next_offset": None,
                "has_more": False,
            },
        ],
        "skipped_projects": [
            {"project": "private", "code": "PROJECT_NOT_FOUND", "message": "Project 'private' not found"}
        ],
        "partial": True,
        "has_more_projects": True,
        "next_project_offset": 20,
    }


@pytest.fixture(params=["plugin-ticket", "tools-ticket", "plugin-ticket_read", "tools-ticket_read"])
def registered(request):
    entry_name, tool = request.param.split("-", 1)
    manager = FastMCP("3874-list-scope")
    payload = grouped_payload()
    callback = Mock(side_effect=lambda **_: copy.deepcopy(payload))
    spies = {
        name: Mock(return_value='{"error":"INVALID_PROJECT"}')
        for name in ("db", "check", "resolve", "schema", "prefix", "ref")
    }
    kwargs = dict(
        mcp_instance=manager,
        get_db_func=spies["db"],
        check_project_func=spies["check"],
        get_project_func=spies["resolve"],
        resolve_schema_func=spies["schema"],
        get_prefix_func=spies["prefix"],
        resolve_prefix_func=spies["ref"],
    )
    entry = register_plugin if entry_name == "plugin" else register_ticketing_tools
    if entry_name == "plugin":
        kwargs["api_router"] = APIRouter()
    # On main, exercise the existing handler's refusal, not a setup TypeError.
    if "list_tickets_func" in inspect.signature(entry).parameters:
        kwargs["list_tickets_func"] = callback
    entry(**kwargs)
    return SimpleNamespace(
        manager=manager, tool=tool, callback=callback, spies=spies, payload=payload, entry_name=entry_name
    )


async def invoke(case, **arguments):
    return parse_tool_response(await case.manager._tool_manager.call_tool(case.tool, {"action": "list", **arguments}))


def no_legacy(case):
    for spy in case.spies.values():
        spy.assert_not_called()
