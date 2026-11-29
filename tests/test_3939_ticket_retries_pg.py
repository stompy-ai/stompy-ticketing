"""Native row/history read-back on MCP, REST and the pinned CLI."""

import pytest

from tests.fixtures_3939_retries import cli_transport, native  # noqa: F401
from tests.tool_response import parse_tool_response


@pytest.mark.asyncio
async def test_native_search_resolves_session_once_and_reads_same_project(native):
    payload = parse_tool_response(await native.manager._tool_manager.call_tool(
        "ticket_search", {"query": "needle", "include_archived": True}
    ))
    assert not payload.get("error"), payload
    assert {row["id"] for row in payload["tickets"]} == set(range(1, 8))
    response = native.client.get("/projects/session_project/tickets/search", params={
        "query": "needle", "include_archived": True,
    })
    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()["tickets"]} == set(range(1, 8))
    assert native.snapshot() == native.before


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("ticket_id,status", [(1, "parked"), (2, "parked"), (3, "parked"),
                                            (4, "parked"), (5, "resolved"), (6, "in_progress")])
async def test_native_retry_reports_unchanged_and_preserves_all_stored_rows(native, door, ticket_id, status):
    for _ in range(2):
        if door == "mcp":
            payload = parse_tool_response(await native.manager._tool_manager.call_tool("ticket", {
                "action": "move", "project": "session_project", "ticket_id": ticket_id, "status": status,
            }))
            assert payload.get("action") == "unchanged", payload
            assert payload["ticket"]["previous_status"] == status
        else:
            response = native.client.post(f"/projects/session_project/tickets/{ticket_id}/move", json={"status": status})
            assert response.status_code == 200, response.text
            payload = response.json()
            assert payload.get("unchanged") is True
        assert payload.get("message") == f"already {status}"
        assert native.snapshot() == native.before
        read = native.client.get(f"/projects/session_project/tickets/{ticket_id}")
        assert read.status_code == 200 and read.json()["status"] == status
        assert len(read.json()["history"]) == 1
    native.maintenance.assert_not_called()
    native.invalidated.assert_not_called()
    native.notified.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_control_native_real_move_still_changes_status_and_records_history(native, door):
    if door == "mcp":
        payload = parse_tool_response(await native.manager._tool_manager.call_tool("ticket", {
            "action": "move", "project": "session_project", "ticket_id": 6, "status": "backlog",
        }))
        assert payload.get("action") == "transitioned", payload
    else:
        response = native.client.post("/projects/session_project/tickets/6/move", json={"status": "backlog"})
        assert response.status_code == 200, response.text
    after = native.snapshot()
    assert after["tickets"][5]["status"] == "backlog"
    assert [(row["old_value"], row["new_value"]) for row in after["ticket_history"]
            if row["field_name"] == "status" and row["id"] not in {
                r["id"] for r in native.before["ticket_history"]
            }] == [("in_progress", "backlog")]
    native.maintenance.assert_called_once()
    assert after["tickets"][6]["archived_at"] is not None
    assert after["tickets"][0]["content_tsvector"] is not None


@pytest.mark.parametrize("ticket_id,status", [(1, "parked"), (5, "resolved"), (6, "in_progress")])
def test_pinned_cli_retries_succeed_and_read_back_unchanged_state(native, tmp_path, ticket_id, status):
    with cli_transport(native.client, tmp_path) as cli:
        moved = cli("move", str(ticket_id), "--status", status)
        assert moved.returncode == 0, moved.stdout + moved.stderr
        # This pin's human output still says 'moved to'; do not claim it consumes
        # the new REST message. The plugin proof pins success and physical state.
        read = cli("get", str(ticket_id))
        assert read.returncode == 0 and status in read.stdout, read.stdout + read.stderr
    assert native.snapshot() == native.before
    native.maintenance.assert_not_called()
    native.invalidated.assert_not_called()
