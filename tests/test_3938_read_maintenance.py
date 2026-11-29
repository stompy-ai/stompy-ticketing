"""READ_ONLY tools cannot archive tickets or repair persisted search vectors."""

import asyncio
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.service import TicketService
from tests.test_service import _mock_conn_and_cursor, _sql_to_str

FIXED_TIME = 1700000000.0


@pytest.fixture
def registered(monkeypatch):
    conn, cur = _mock_conn_and_cursor()
    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"count": 0}
    # Unknown endpoint means a previous test cannot throttle this decision away.
    conn.get_dsn_parameters.side_effect = RuntimeError("no endpoint metadata")
    archive = Mock(return_value=0)
    backfill = Mock(return_value=0)
    monkeypatch.setattr(TicketService, "archive_stale_tickets", archive)
    monkeypatch.setattr(TicketService, "_backfill_null_tsvectors", backfill)

    @contextmanager
    def connection(project=None, *, require_write=False):
        assert project == "demo" and require_write is False
        yield conn

    manager = FastMCP("3938-maintenance")
    register_ticketing_tools(
        manager, connection, lambda project: None, lambda project: project,
        resolve_schema_func=lambda project: project,
    )
    return manager, archive, backfill, cur


READS = [
    ("ticket_read", {"action": "list"}),
    ("ticket_board", {"view": "summary"}),
    ("ticket_search", {"query": "needle"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", READS)
async def test_readonly_mcp_never_runs_archive_or_backfill(registered, tool, arguments):
    manager, archive, backfill, _ = registered
    metadata = next(t for t in await manager.list_tools() if t.name == tool)
    assert metadata.annotations.readOnlyHint is True
    result = await manager._tool_manager.call_tool(tool, {"project": "demo", **arguments})
    assert '"error"' not in result and "error:" not in result, result
    archive.assert_not_called()
    backfill.assert_not_called()


@pytest.mark.asyncio
async def test_readonly_search_matches_and_ranks_null_vectors_without_a_write(registered):
    manager, _, backfill, cur = registered
    await manager._tool_manager.call_tool("ticket_search", {"project": "demo", "query": "needle"})
    selects = [_sql_to_str(call.args[0]) for call in cur.execute.call_args_list]
    assert len(selects) == 1, selects
    query = selects[0]
    # Both ranking and matching need the same computed fallback, never UPDATE.
    assert query.count("COALESCE(content_tsvector,") == 2, query
    assert "to_tsvector('english'," in query and "title" in query and "description" in query
    assert "UPDATE" not in query
    assert cur.execute.call_args.args[1] == ["needle", "needle", 20]
    backfill.assert_not_called()


@pytest.mark.asyncio
async def test_control_legacy_mixed_reader_still_runs_maintenance(registered):
    manager, archive, backfill, _ = registered
    result = await manager._tool_manager.call_tool("ticket", {"action": "list", "project": "demo"})
    assert '"error"' not in result and "error:" not in result, result
    archive.assert_called_once()
    backfill.assert_not_called()


def test_control_direct_service_search_keeps_both_maintenance_calls(registered):
    _, archive, backfill, cur = registered
    conn = cur.connection
    # The shared fixture's actual connection, rather than cursor.connection's mock.
    conn, _ = _mock_conn_and_cursor()
    conn.get_dsn_parameters.side_effect = RuntimeError("no endpoint metadata")
    conn.cursor.return_value.fetchall.return_value = []
    TicketService().search_tickets(conn, "demo", "needle")
    archive.assert_called_once()
    backfill.assert_called_once()


@pytest.mark.asyncio
async def test_readonly_policy_is_task_local_and_resets_after_failure():
    from stompy_ticketing.read_maintenance import readonly_maintenance, is_readonly

    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        with readonly_maintenance():
            assert is_readonly() is True
            entered.set()
            await release.wait()
            with readonly_maintenance():
                assert is_readonly() is True
            assert is_readonly() is True
        assert is_readonly() is False

    task = asyncio.create_task(read())
    try:
        await entered.wait()
        assert is_readonly() is False
        with pytest.raises(ValueError, match="3938 failed read"):
            with readonly_maintenance():
                raise ValueError("3938 failed read")
        assert is_readonly() is False
    finally:
        release.set()
        await task
    assert is_readonly() is False
