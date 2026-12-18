"""A move must never report success after discarding a resolution."""

import pytest

from stompy_ticketing.models import TicketResponse
from tests.test_4179_audit import world  # noqa: F401
from tests.test_ticket_payloads_1923_1895_1908 import SCHEMA, _register
from tests.tool_response import parse_tool_response

NOTE = "Keep stand B for teaching."


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(dict(action="move", ticket_id=5), id="single"),
        pytest.param(dict(action="batch_move", ticket_ids="5,6"), id="preview"),
        pytest.param(dict(action="batch_move", ticket_ids="5,6", confirm=True), id="confirmed"),
    ],
)
@pytest.mark.parametrize("resolution", [NOTE, "decided", ""], ids=["note", "status", "empty"])
async def test_move_refuses_resolution_without_writing_or_echoing(arguments, resolution):
    tools, service = _register()
    service.transition_ticket.return_value = TicketResponse(
        id=5, title="Hive", type="decision", status="decided", priority="medium"
    )
    service.batch_transition.return_value = {"succeeded": 2}
    raw = await tools["ticket"](project=SCHEMA, status="decided", resolution=resolution, **arguments)
    service.transition_ticket.assert_not_called()
    service.batch_transition.assert_not_called()
    assert NOTE not in raw
    answer = parse_tool_response(raw)
    assert answer["success"] is False
    assert answer["error"] == "INVALID_ARGUMENT"
    assert all(word in answer["message"] for word in ("resolution", "append", "close"))


async def test_ignored_rationale_cannot_close_a_decision(world):
    world.query("UPDATE tickets SET type='decision', status='open' WHERE id=2")
    result = await world.call("mcp", "move", tid=2, status="decided", resolution=NOTE)
    assert world.query("SELECT status FROM tickets WHERE id=2") == [{"status": "open"}]
    assert not world.query("SELECT 1 FROM ticket_history WHERE ticket_id=2")
    assert result["error"] == "INVALID_ARGUMENT"
    closed = await world.call("mcp", "close", tid=2, resolution=NOTE)
    assert closed["note_kept"] and closed["closed_as"] == "decided"
    assert NOTE in world.query("SELECT description FROM tickets WHERE id=2")[0]["description"]
