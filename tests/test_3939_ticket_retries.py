"""Session search and idempotent move decisions, through registered tools."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.models import SearchResult
from stompy_ticketing.service import InvalidTransitionError, TicketService, get_all_statuses
from tests.test_service import FIXED_TIME, _make_history_row, _make_ticket_row, _mock_conn_and_cursor, _sql_to_str
from tests.tool_response import parse_tool_response


@pytest.fixture
def search(monkeypatch):
    conn, _ = _mock_conn_and_cursor()
    acquired = Mock()
    resolve = Mock(side_effect=lambda project: "session_project" if project is None else project)
    check = Mock(side_effect=lambda project: (
        None if project == "session_project" else '{"error":"INVALID_PROJECT"}'
    ))
    schema = Mock(return_value="physical_project")
    query = Mock(return_value=SearchResult(tickets=[], total=0, query="needle"))
    monkeypatch.setattr(TicketService, "search_tickets", query)

    @contextmanager
    def connection(project=None, *, require_write=False):
        acquired(project, require_write=require_write)
        yield conn

    manager = FastMCP("3939-search")
    register_ticketing_tools(manager, connection, check, resolve, resolve_schema_func=schema)
    return SimpleNamespace(manager=manager, resolve=resolve, check=check, schema=schema,
                           acquired=acquired, query=query)


@pytest.mark.asyncio
async def test_search_uses_session_project_for_validation_and_acquisition(search):
    payload = parse_tool_response(await search.manager._tool_manager.call_tool("ticket_search", {"query": "needle"}))
    assert not payload.get("error"), payload
    search.resolve.assert_called_once_with(None)
    search.check.assert_called_once_with("session_project")
    search.acquired.assert_called_once_with("session_project", require_write=False)
    search.schema.assert_called_once_with("session_project")
    assert search.query.call_args.args[1:3] == ("physical_project", "needle")


@pytest.mark.asyncio
async def test_control_search_without_session_refuses_before_database(search):
    search.resolve.return_value = None
    search.resolve.side_effect = None
    payload = parse_tool_response(await search.manager._tool_manager.call_tool("ticket_search", {"query": "needle"}))
    assert payload["error"] == "INVALID_PROJECT"
    search.acquired.assert_not_called()
    search.query.assert_not_called()


@pytest.mark.asyncio
async def test_control_session_resolution_error_refuses_before_database(search):
    search.resolve.side_effect = ValueError("No project selected; pass project=")
    payload = parse_tool_response(await search.manager._tool_manager.call_tool("ticket_search", {"query": "needle"}))
    assert payload.get("error") and "No project selected" in payload.get("message", ""), payload
    search.acquired.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", ["missing", "unauthorized", "session_project"])
async def test_control_explicit_project_is_never_replaced_by_session(search, explicit):
    payload = parse_tool_response(await search.manager._tool_manager.call_tool(
        "ticket_search", {"query": "needle", "project": explicit}
    ))
    search.resolve.assert_called_once_with(explicit)
    search.check.assert_called_once_with(explicit)
    if explicit == "session_project":
        assert not payload.get("error"), payload
        search.acquired.assert_called_once_with(explicit, require_write=False)
    else:
        assert payload["error"] == "INVALID_PROJECT"
        search.acquired.assert_not_called()


@pytest.fixture
def move(monkeypatch):
    conn, cur = _mock_conn_and_cursor()
    maintenance = Mock()
    monkeypatch.setattr("stompy_ticketing.write_maintenance.maintain", maintenance)
    monkeypatch.setattr("stompy_ticketing.service.time.time", lambda: FIXED_TIME)
    cur.fetchall.return_value = [_make_history_row(old_value="triage", new_value="confirmed")]
    return SimpleNamespace(conn=conn, cur=cur, maintenance=maintenance, service=TicketService())


STATUSES = [(kind, status) for kind in ("task", "bug", "feature", "decision")
            for status in get_all_statuses(kind)]


@pytest.mark.parametrize("kind,status", STATUSES)
def test_same_status_preserves_row_and_history_without_commit_or_maintenance(move, kind, status):
    row = _make_ticket_row(type=kind, status=status, metadata='{"parked":{"reason":"later"}}')
    move.cur.fetchone.return_value = row.copy()
    result = move.service.transition_ticket(move.conn, "demo", 1, status)
    assert result.unchanged is True and result.message == f"already {status}"
    assert result.status == status and result.updated_at == row["updated_at"]
    assert result.metadata == {"parked": {"reason": "later"}}
    assert result.history[0].old_value == "triage"
    assert all(_sql_to_str(call.args[0]).lstrip().startswith("SELECT")
               for call in move.cur.execute.call_args_list)
    move.conn.commit.assert_not_called()
    move.maintenance.assert_not_called()


@pytest.mark.parametrize("kind,status,target", [
    ("task", "backlog", "resolved"), ("bug", "mystery", "mystery"),
    ("unknown", "parked", "parked"),
])
def test_control_invalid_transition_or_unknown_status_still_refuses(move, kind, status, target):
    move.cur.fetchone.return_value = _make_ticket_row(type=kind, status=status)
    with pytest.raises((InvalidTransitionError, ValueError)):
        move.service.transition_ticket(move.conn, "demo", 1, target)
    move.conn.commit.assert_not_called()
    move.maintenance.assert_not_called()


def test_control_entering_parked_still_requires_reason(move):
    move.cur.fetchone.return_value = _make_ticket_row()
    with pytest.raises(InvalidTransitionError, match="reason"):
        move.service.transition_ticket(move.conn, "demo", 1, "parked")
    move.conn.commit.assert_not_called()
    move.maintenance.assert_not_called()


@pytest.mark.parametrize("arguments", [{"reason": "not a park"}, {"revisit_by": "2027-01-01"}])
def test_control_same_status_nonpark_arguments_still_refuse(move, arguments):
    move.cur.fetchone.return_value = _make_ticket_row(status="backlog")
    with pytest.raises(InvalidTransitionError):
        move.service.transition_ticket(move.conn, "demo", 1, "backlog", **arguments)
    move.conn.commit.assert_not_called()
    move.maintenance.assert_not_called()


def test_control_real_move_still_commits_and_maintains(move):
    move.cur.fetchone.side_effect = [_make_ticket_row(), _make_ticket_row(status="in_progress")]
    result = move.service.transition_ticket(move.conn, "demo", 1, "in_progress")
    assert result.status == "in_progress" and getattr(result, "unchanged", None) is not True
    move.conn.commit.assert_called_once()
    move.maintenance.assert_called_once_with(move.service, move.conn, "demo")


def test_identical_park_retry_preserves_existing_reason_and_revisit_date(move):
    move.cur.fetchone.return_value = _make_ticket_row(status="parked", metadata='{"parked":{"reason":"original","revisit_by":"2027-01-01"}}')
    result = move.service.transition_ticket(move.conn, "demo", 1, "parked", reason="original", revisit_by="2027-01-01")
    assert result.unchanged is True and result.metadata == {"parked": {"reason": "original", "revisit_by": "2027-01-01"}}
    move.conn.commit.assert_not_called()
    move.maintenance.assert_not_called()


async def bug_move(move, current_status):
    row = _make_ticket_row(
        type="bug", status="resolved", metadata='{"reporter_email":"reporter@example.test"}'
    )
    move.cur.fetchone.side_effect = [{**row, "status": current_status}, row]
    notify = Mock()

    @contextmanager
    def connection(project=None, *, require_write=False):
        assert require_write is True
        yield move.conn

    manager = FastMCP("3939-move")
    register_ticketing_tools(manager, connection, lambda project: None, lambda project: project,
                            resolve_schema_func=lambda project: "mcp_global", notify_resolution_func=notify)
    payload = parse_tool_response(await manager._tool_manager.call_tool("ticket", {
        "action": "move", "ticket_id": 1, "status": "resolved", "project": "demo",
    }))
    return payload, notify


@pytest.mark.asyncio
async def test_control_real_terminal_bug_move_still_notifies_and_reports_transition(move):
    payload, notify = await bug_move(move, "in_progress")
    assert payload.get("action") == "transitioned" and "message" not in payload, payload
    notify.assert_called_once_with(report={"id": 1, "title": "Test ticket", "user_email": "reporter@example.test"},
                                   new_status="resolved")
    move.conn.commit.assert_called_once()
    move.maintenance.assert_called_once()


@pytest.mark.asyncio
async def test_terminal_bug_retry_does_not_notify_and_reports_current_previous_status(move):
    payload, notify = await bug_move(move, "resolved")
    assert payload.get("action") == "unchanged" and payload.get("message") == "already resolved", payload
    assert payload["ticket"]["previous_status"] == "resolved"
    notify.assert_not_called()
    move.maintenance.assert_not_called()
