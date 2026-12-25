"""Contract checks for the ticket action vocabulary."""

import pytest

from tests.test_4179_audit import world  # noqa: F401


@pytest.mark.parametrize("batch", [False, True])
async def test_date_only_revision(world, batch):
    await world.call("mcp", "move", tid=2, status="parked", reason="Later", revisit_by="2030-01-01")

    async def revise():
        kw = dict(status="parked", revisit_by="2032-05-01")
        if batch:
            result = await world.call("mcp", "batch_move", ticket_ids="2", confirm=True, **kw)
            return result["results"][0]
        return await world.call("mcp", "move", tid=2, **kw)

    await revise()
    retry = await revise()
    assert retry.get("unchanged") or retry.get("action") == "unchanged", retry
    assert world.query(
        "SELECT metadata::json->'parked'->>'reason' AS reason FROM tickets WHERE id=2"
    ) == [dict(reason="Later")]
    assert world.query(
        "SELECT old_value,new_value FROM ticket_history WHERE ticket_id=2 AND field_name='parked_revisit_by'"
    ) == [dict(old_value="2030-01-01", new_value="2032-05-01")]


@pytest.mark.parametrize("batch", [False, True])
async def test_alias_collision_no_write(world, batch):
    verb = "batch_close" if batch else "close"
    options = dict(ticket_ids="2", confirm=True) if batch else dict(tid=2)
    result = await world.call("mcp", verb, note="Secret", reason="Other", **options)
    assert result["success"] is False
    assert "reason" in result["message"] and "note" in result["message"]
    assert "Secret" not in str(result)
    assert world.query("SELECT status FROM tickets WHERE id=2") == [dict(status="triage")]
    same = await world.call(
        "mcp", verb, note="Secret", reason="Secret", resolution="Secret", **options
    )
    assert (same["results"][0] if batch else same)["note_kept"] is True


@pytest.mark.parametrize("unused", [None, ""])
async def test_empty_unused_resolution_is_harmless(world, unused):
    await world.call("mcp", "move", tid=2, status="confirmed", resolution=unused)
    assert world.query("SELECT status FROM tickets WHERE id=2") == [dict(status="confirmed")]


def test_every_ticket_text_parameter_has_a_consumer():
    from stompy_ticketing.ticket_text import ALL_TEXT, TEXT_FIELDS, check_text
    from tests.schema_contract_3996 import capture

    props = capture()["tools"]["ticket"]["inputSchema"]["properties"]
    assert set(props["action"]["enum"]) == set(TEXT_FIELDS)
    controls = {
        "action",
        "project",
        "projects",
        "ticket_id",
        "ticket_ids",
        "limit",
        "offset",
        "project_offset",
        "per_project_limit",
        "dry_run",
        "confirm",
        "expected_updated_at",
        "include_archived",
        "ttl_minutes",
    }
    assert set(props) - controls == ALL_TEXT
    for action, accepted in TEXT_FIELDS.items():
        check_text(action, dict(agent_label="astra", fields="card", grep="any*"))
        for key in ALL_TEXT:
            check_text(action, {key: None})
            check_text(action, {key: ""})
            if action in {"get", "list", "list_tags", "history"}:
                check_text(action, {key: "extra read argument"})
            elif key not in accepted and key not in {"agent_label", "fields", "grep"}:
                with pytest.raises(ValueError, match=key) as refusal:
                    check_text(action, {key: "private marker"})
                assert "private marker" not in str(refusal.value)
                message = str(refusal.value)
                if key in {"assignee", "priority", "tags", "type", "title"}:
                    assert "update" in message and "Use append" not in message
                    if action in {"claim", "release"} and key == "assignee":
                        assert "calling account" in message
                else:
                    target = {"status": "move", "revisit_by": "move", "resolution": "close"}.get(key, "append")
                    assert f'action="{target}"' in message


def test_mixed_date_only_preview_and_write(world):
    from stompy_ticketing import api_routes
    from stompy_ticketing.service import TicketService

    world.query(
        """UPDATE tickets SET status='parked', metadata='{"parked":{"reason":"Late"}}' WHERE id=2"""
    )
    for confirm in [False, True]:
        with api_routes._get_db_for_project("demo", require_write=True) as db:
            result = TicketService().batch_transition(
                db,
                world.schema,
                [2, 3],
                "parked",
                changed_by="107",
                confirm=confirm,
                revisit_by="2031-02-01",
            )
        assert result.succeeded == result.failed == 1
        assert "reason" in result.results[1].error
        assert (
            "2031-02-01" in world.query("SELECT metadata FROM tickets WHERE id=2")[0]["metadata"]
        ) == confirm


def test_controls_ignored_only_when_unused():
    from stompy_ticketing.models import TicketUpdate
    from pydantic import ValidationError

    extras = dict(agent_label="astra", fields="card", grep="any*")
    assert TicketUpdate(title="Revised", **extras).model_dump(exclude_unset=True) == {
        "title": "Revised"
    }
    with pytest.raises(ValidationError, match="note"):
        TicketUpdate(title="Revised", note="Keep this", **extras)


@pytest.mark.parametrize("key", ["priority", "tags", "type", "assignee"])
def test_unused_metadata_names_the_update_field(key):
    from pydantic import ValidationError
    from stompy_ticketing.models import BatchCloseRequest

    with pytest.raises(ValidationError) as caught:
        BatchCloseRequest(ticket_ids=[1], **{key: "private marker"})
    message = caught.value.errors()[0]["msg"]
    assert key in message and "update" in message
    assert "private marker" not in message
