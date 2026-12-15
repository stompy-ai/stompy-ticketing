"""Every door reads without archive/history/backfill writes; writes maintain."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.models import TicketCreate, TicketListFilters, TicketUpdate
from stompy_ticketing.service import TicketService
from tests.test_service import FIXED_TIME, _make_ticket_row, _mock_conn_and_cursor, _sql_to_str


@pytest.fixture
def registered(monkeypatch, request):
    conn, cur = _mock_conn_and_cursor()
    cur.fetchall.return_value = []
    cur.fetchone.return_value = {"count": 0}
    conn.get_dsn_parameters.return_value = {
        "host": "t3938", "port": "5432", "dbname": request.node.nodeid,
    }
    archive, backfill = Mock(return_value=0), Mock(return_value=0)
    monkeypatch.setattr(TicketService, "archive_stale_tickets", archive)
    monkeypatch.setattr(TicketService, "_backfill_null_tsvectors", backfill)
    monkeypatch.setattr("stompy_ticketing.service.time.time", lambda: FIXED_TIME)

    @contextmanager
    def connection(project=None, *, require_write=False):
        assert project == "demo" and require_write is False
        yield conn

    manager = FastMCP("3938-maintenance")
    register_ticketing_tools(manager, connection, lambda project: None, lambda project: project,
                            resolve_schema_func=lambda project: project)
    return manager, archive, backfill, conn, cur


READS = [
    ("ticket_read", {"action": "list"}),
    ("ticket", {"action": "list"}),
    ("ticket_board", {"view": "summary"}),
    ("ticket_search", {"query": "needle"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,arguments", READS)
async def test_mcp_read_never_runs_archive_or_backfill(registered, tool, arguments):
    manager, archive, backfill, conn, _ = registered
    result = await manager._tool_manager.call_tool(tool, {"project": "demo", **arguments})
    assert '"error"' not in result and "error:" not in result, result
    archive.assert_not_called()
    backfill.assert_not_called()
    conn.commit.assert_not_called()


@pytest.mark.parametrize("operation", ["list", "board", "search"])
def test_direct_service_read_never_runs_maintenance(registered, operation):
    _, archive, backfill, conn, _ = registered
    service = TicketService()
    if operation == "list":
        service.list_tickets(conn, "demo", fields="full")
    elif operation == "board":
        service.board_view(conn, "demo", view="summary")
    else:
        service.search_tickets(conn, "demo", "needle")
    archive.assert_not_called()
    backfill.assert_not_called()
    conn.commit.assert_not_called()


def test_search_has_parameterized_read_time_fallback_for_null_vectors(registered):
    _, _, backfill, conn, cur = registered
    TicketService().search_tickets(conn, "demo", "needle other", include_archived=True)
    query, params = cur.execute.call_args.args
    text = _sql_to_str(query)
    assert "content_tsvector IS NULL" in text, text
    assert text.count("to_tsquery('english', %s)") == 3, text
    assert "to_tsvector('english'," in text and "title" in text and "description" in text
    assert params == ["needle | other", "needle | other", "needle | other", 20]
    assert "needle" not in text and "other" not in text
    assert "UPDATE" not in text
    backfill.assert_not_called()


@pytest.mark.parametrize("operation", ["list", "board", "search", "tags"])
def test_every_default_read_applies_logical_stale_rule(registered, operation):
    _, _, _, conn, cur = registered
    service = TicketService()
    if operation == "list":
        service.list_tickets(conn, "demo", TicketListFilters(), fields="full")
    elif operation == "board":
        service.board_view(conn, "demo", view="summary")
    elif operation == "search":
        service.search_tickets(conn, "demo", "needle")
    else:
        service.list_tags(conn, "demo")
    queries = [(str(_sql_to_str(c.args[0])), c.args[1] if len(c.args) > 1 else [])
               for c in cur.execute.call_args_list]
    selected = [(query, params) for query, params in queries if "FROM demo.tickets" in query]
    assert selected, queries
    for query, params in selected:
        assert "closed_at" in query and "status" in query, query
        assert FIXED_TIME - 1_209_600 in params, params
        assert "resolved" in params and "done" in params, params


@pytest.mark.parametrize("operation", ["create", "append", "update", "move", "close"])
def test_successful_write_runs_both_throttled_maintenance_kinds(registered, operation):
    _, archive, backfill, conn, cur = registered
    cur.fetchone.return_value = _make_ticket_row()
    service = TicketService()
    if operation == "create":
        result = service.create_ticket(conn, "demo", TicketCreate(title="3938 write"), changed_by="107")
    elif operation == "append":
        result = service.append_description(conn, "demo", 1, "3938 append")
    elif operation == "update":
        result = service.update_ticket(conn, "demo", 1, TicketUpdate(title="3938 changed"))
    elif operation == "move":
        result = service.transition_ticket(conn, "demo", 1, "in_progress")
    else:
        result = service.close_ticket(conn, "demo", 1)
    assert result is not None
    archive.assert_called_once_with(conn, "demo")
    backfill.assert_called_once_with(conn, "demo")


def test_control_refused_write_does_not_run_maintenance(registered):
    _, archive, backfill, conn, _ = registered
    with pytest.raises(ValueError, match="non-empty"):
        TicketService().append_description(conn, "demo", 1, " ")
    archive.assert_not_called()
    backfill.assert_not_called()


def test_missing_ticket_write_does_not_run_maintenance(registered):
    _, archive, backfill, conn, cur = registered
    cur.fetchone.return_value = None
    assert TicketService().append_description(conn, "demo", 999, "missing") is None
    archive.assert_not_called()
    backfill.assert_not_called()


@pytest.mark.parametrize("status,closed,stored,expected", [
    ("resolved", 1.0, None, 1_209_601.0),
    ("resolved", FIXED_TIME - 1_209_600, None, None),
    ("resolved", FIXED_TIME - 1_209_600 + 1, None, None),
    ("triage", 1.0, None, None),
    ("resolved", None, None, None),
    ("unknown", 1.0, None, None),
    ("resolved", 1.0, 42.0, 42.0),
    ("triage", 1.0, 0.0, 0.0),
])
def test_archival_projection_is_due_deadline_and_never_mutates_row(
    registered, status, closed, stored, expected
):
    row = _make_ticket_row(type="bug", status=status, closed_at=closed, archived_at=stored)
    before = row.copy()
    assert TicketService()._row_to_response(row).archived_at == expected
    assert row == before
