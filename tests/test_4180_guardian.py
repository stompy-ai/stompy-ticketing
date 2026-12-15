"""Guardian calls the Python service directly. User-facing doors never trust its name."""

import pytest

from stompy_ticketing.models import TicketCreate
from stompy_ticketing.service import TicketService
from stompy_ticketing.ticket_audit import AuditRefusal
from tests.test_4179_audit import world  # noqa: F401
from tests.test_4180_history import audit  # noqa: F401


def test_guardian_direct_create(audit):
    with audit.connect() as db:
        ticket = TicketService().create_ticket(
            db, audit.schema, TicketCreate(title="alert"), changed_by="ivory-guardian"
        )
    assert (
        audit.query("SELECT created_by FROM tickets WHERE id=4")[0]["created_by"]
        == "ivory-guardian"
    )
    (event,) = audit.events()
    assert (event["ticket_id"], event["field_name"], event["changed_by"]) == (
        ticket.id,
        "created",
        "ivory-guardian",
    )


@pytest.mark.parametrize("name", ["system:client_error", "ivory-guardian ", "anonymous", None])
def test_unrecognized_writer(audit, name):
    with audit.connect() as db, pytest.raises(AuditRefusal) as exc:
        TicketService().create_ticket(
            db, audit.schema, TicketCreate(title="alert"), changed_by=name
        )
    assert exc.value.code == "ACTOR_REQUIRED"
    assert not audit.query("SELECT id FROM tickets WHERE id>3")
    assert not audit.events()


async def test_mcp_cannot_claim_guardian(audit):
    audit.actor = "ivory-guardian"
    result = await audit.call("mcp", "create", tid=None, title="alert")
    assert "ACTOR_REQUIRED" in str(result), result
    assert not audit.query("SELECT id FROM tickets WHERE id>3")
    assert not audit.events()


def test_rest_cannot_claim_guardian(audit):
    audit.actor = "ivory-guardian"
    path = "/projects/demo/tickets/2"
    refused = audit.client.post(path + "/links", json={"target_id": 3, "link_type": "blocks"})
    assert refused.status_code == 403 and "ACTOR_REQUIRED" in refused.text
    assert not audit.events()
    assert not audit.query("SELECT id FROM ticket_links WHERE source_id=2 AND target_id=3")

    # PUT accepts missing actors. Its history exposes a spoof even if the
    # numeric link check independently rejects the same name.
    response = audit.client.put(path, json={"title": "updated"})
    assert response.status_code == 200, response.text
    (event,) = audit.events()
    assert (event["ticket_id"], event["field_name"], event["changed_by"]) == (2, "title", None)
