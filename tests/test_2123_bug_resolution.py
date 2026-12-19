"""STOMPY-2123: missing evidence stops the whole request before the first write."""

import pytest

from stompy_ticketing.service import InvalidTransitionError, TicketService
from tests.test_4179_audit import world  # noqa: F401
from tests.test_service import _make_ticket_row, _mock_conn_and_cursor


@pytest.mark.parametrize("action", ["move", "close", "note", "status"])
def test_bug_resolution_requires_evidence(action):
    row = _make_ticket_row(type="bug", status="in_progress")
    conn, cur = _mock_conn_and_cursor(fetchone_value=row)
    service = TicketService()
    notes = {"note": "customer-private: fixed and tested", "status": "resolved"}
    with pytest.raises(InvalidTransitionError, match="merge evidence") as error:
        if action == "move":
            service.transition_ticket(conn, "demo", 1, "resolved")
        else:
            service.close_ticket(conn, "demo", 1, resolution=notes.get(action))
    assert "customer-private" not in str(error.value)
    assert all("UPDATE " not in str(c.args[0]).replace("FOR UPDATE", "")
               and "INSERT " not in str(c.args[0]) for c in cur.execute.call_args_list)
    conn.commit.assert_not_called()


@pytest.mark.parametrize("action,target", [
    ("close", None), ("move", "done"), ("move", "shipped"), ("move", "resolved"),
])
@pytest.mark.parametrize("confirm", [False, True], ids=["preview", "confirm"])
def test_batch_refuses_before_writing_first_ticket(world, action, target, confirm):
    kind, status = ("feature", "proposed") if target == "shipped" else ("task", "backlog")
    world.query("UPDATE tickets SET type=%s,status=%s WHERE id=1", (kind, status))
    # nextval survives rollback, so even a write followed by a rollback is observable.
    world.query("""
        CREATE SEQUENCE write_probe;
        CREATE FUNCTION touch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN PERFORM nextval('write_probe'); RETURN NEW; END $$;
        CREATE TRIGGER touched BEFORE UPDATE ON tickets FOR EACH ROW EXECUTE FUNCTION touch();
        CREATE TRIGGER history BEFORE INSERT ON ticket_history FOR EACH ROW EXECUTE FUNCTION touch();
    """)
    body = {"ticket_ids": [1, 2, 3], "confirm": confirm}
    if target:
        body["status"] = target
    response = world.client.post("/projects/demo/tickets/batch/" + action, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert world.query("SELECT is_called FROM write_probe") == [{"is_called": False}]
    assert (result["succeeded"], result["failed"], result["dry_run"]) == (0, 3, not confirm)
    assert [r["ticket_id"] for r in result["results"]] == [1, 2, 3]
    assert all("merge evidence" in r["error"] and "2, 3" in r["error"] for r in result["results"])
    world.invalidated.assert_not_called()


@pytest.mark.parametrize("note", [
    "Acceptance met on main e6c9a784, per STOMPY-4215 pass 2",
    "PR #2124 merged", "PR 2124", "#2124", "https://github.com/acme/demo/pull/42",
    "no_code_change: duplicate", "no_code_change: cannot reproduce",
    "no_code_change: fixed elsewhere in STOMPY-1987",
])
async def test_evidence_kept_in_the_same_close(world, note):
    result = await world.call("mcp", "close", resolution=note)
    assert result["closed_as"] == "resolved" and result["note_kept"]
    saved, = world.query("SELECT description,status FROM tickets WHERE id=1")
    assert saved["status"] == "resolved" and note in saved["description"]
    assert [r["field_name"] for r in world.query(
        "SELECT field_name FROM ticket_history WHERE ticket_id=1 AND changed_by='107' ORDER BY id"
    )][-2:] == ["status", "description_appended"]


async def test_wont_fix_and_task_still_close(world):
    world.query("UPDATE tickets SET type='task',status='backlog' WHERE id=2")
    await world.call("mcp", "close", resolution="wont_fix")
    await world.call("mcp", "close", tid=2)
    assert world.query("SELECT status FROM tickets WHERE id IN (1,2) ORDER BY id") == [
        {"status": "wont_fix"}, {"status": "done"},
    ]


@pytest.mark.parametrize("note", [
    "STOMPY-1234567", "20260912", "in 6.6.57", "PR #0", "commit abc123",
    "no_code_change", "no_code_change:   ", "no_code_change: fixed elsewhere",
])
def test_incomplete_references_do_not_resolve_a_bug(note):
    conn, _ = _mock_conn_and_cursor(fetchone_value=_make_ticket_row(type="bug", status="triage"))
    with pytest.raises(InvalidTransitionError, match="merge evidence"):
        TicketService().close_ticket(conn, "demo", 1, resolution=note)
    conn.commit.assert_not_called()


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_move_cannot_bypass_evidence(world, door):
    result = await world.call(door, "move", status="resolved")
    assert "merge evidence" in str(result)
    assert world.query("SELECT status FROM tickets WHERE id=1") == [{"status": "triage"}]


async def test_mcp_batch_requires_and_retains_shared_evidence(world):
    args = dict(ticket_ids=[1, 2], confirm=True)
    refused = await world.call("mcp", "batch_close", resolution="tested", **args)
    assert refused["failed"] == 2 and "1, 2" in refused["results"][0]["error"]
    note = "Acceptance met on main e6c9a784, per STOMPY-4215 pass 2"
    accepted = await world.call("mcp", "batch_close", resolution=note, **args)
    assert accepted["succeeded"] == 2
    assert world.query("SELECT id FROM tickets WHERE status='resolved' AND description LIKE %s ORDER BY id",
                       ("%" + note + "%",)) == [{"id": 1}, {"id": 2}]


@pytest.mark.parametrize("action", ["batch_close", "batch_move"])
def test_one_missing_bug_blocks_the_batch_after_only_a_read(action):
    conn, cur = _mock_conn_and_cursor(rows=[
        {"id": 1, "type": "task", "status": "backlog"},
        {"id": 2, "type": "bug", "status": "triage"},
    ])
    service = TicketService()
    if action == "batch_close":
        result = service.batch_close(conn, "demo", [1, 2], confirm=True)
    else:
        result = service.batch_transition(conn, "demo", [1, 2], "done", confirm=True)
    assert (result.succeeded, result.failed) == (0, 2)
    assert all("bug IDs 2." in item.error for item in result.results)
    cur.execute.assert_called_once()
    assert "SELECT " in str(cur.execute.call_args.args[0])
    conn.commit.assert_not_called()
