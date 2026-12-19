"""A type edit based on a stale status must leave no audit trail."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import pytest
from fastapi.testclient import TestClient

from stompy_ticketing import api_routes
from tests.test_4179_audit import world  # noqa: F401

PATH = "/projects/demo/tickets/2"


def test_type_edit_losing_to_move_returns_conflict_without_phantom_history(world):
    # Both bug and task admit in_progress. Only bug admits wont_fix.
    world.query("UPDATE tickets SET status='in_progress' WHERE id=2")
    with (
        TestClient(world.client.app, raise_server_exceptions=False) as client,
        ThreadPoolExecutor(max_workers=1) as pool,
        api_routes._get_db_for_project("demo", require_write=True) as mover,
        mover.cursor() as cur,
    ):
        cur.execute("SELECT id FROM tickets WHERE id=2 FOR UPDATE")
        edit = pool.submit(client.put, PATH, json={"type": "task"})
        # The edit can read the original row, but its UPDATE must wait for us.
        # Observe the actual lock edge, never guess from elapsed time.
        deadline = monotonic() + 10
        while monotonic() < deadline and not edit.done():
            cur.execute(
                "SELECT 1 FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            if cur.fetchone():
                break
        else:
            pytest.fail("the second connection never waited for the mover")
        api_routes._service.transition_ticket(
            mover, world.schema, 2, "wont_fix", changed_by="108"
        )
        response = edit.result(timeout=10)

    (ticket,) = world.query("SELECT type, status, updated_at FROM tickets WHERE id=2")
    assert (ticket["type"], ticket["status"]) == ("bug", "wont_fix")
    history = world.query(
        "SELECT field_name, old_value, new_value FROM ticket_history WHERE ticket_id=2 ORDER BY id"
    )
    assert (response.status_code, [tuple(row.values()) for row in history]) == (
        409,
        [("status", "in_progress", "wont_fix")],
    )
    detail = response.json()["detail"]
    assert detail["error_code"] == "CONFLICT"
    assert detail["expected_updated_at"] == 2
    assert detail["current_updated_at"] == ticket["updated_at"]
    world.invalidated.assert_not_called()


def test_uncontended_type_edit_records_one_change(world):
    world.query("UPDATE tickets SET status='in_progress' WHERE id=2")
    response = world.client.put(PATH, json={"type": "task"})
    assert response.status_code == 200, response.text
    assert response.json()["type"] == "task"
    assert world.query(
        "SELECT field_name, old_value, new_value FROM ticket_history WHERE ticket_id=2"
    ) == [dict(field_name="type", old_value="bug", new_value="task")]


def test_status_guard_miss_rolls_back_before_history():
    """Exercise the conflict path even in the plugin's PG-free CI job."""
    from stompy_ticketing.models import TicketUpdate
    from stompy_ticketing.service import TicketService
    from tests.test_service import _make_ticket_row, _mock_conn_and_cursor

    conn, cur = _mock_conn_and_cursor()
    cur.fetchone.side_effect = [
        _make_ticket_row(type="bug", status="in_progress", updated_at=2),
        None,
        {"updated_at": 3},
    ]
    with pytest.raises(TicketService.Conflict):
        TicketService().update_ticket(conn, "demo", 1, TicketUpdate(type="task"))
    conn.rollback.assert_called()
    conn.commit.assert_not_called()
    assert all(
        "ticket_history" not in str(call.args[0]) for call in cur.execute.call_args_list
    )
