"""Close receipts must agree with the committed note, even on a retry."""

import pytest

from tests.test_4179_audit import world  # noqa: F401

NOTE = "Keep the west hive for teaching.\nRevisit next year."


def finish(w):
    w.query(
        "UPDATE tickets SET type='task',status='cancelled',closed_at=extract(epoch from now()),description='First' WHERE id=2"
    )


def snapshot(w):
    return w.query("SELECT status,closed_at,updated_at,description FROM tickets WHERE id=2")[0]


async def batch(w, door, resolution, confirm, ids=(2,)):
    if door == "mcp":
        return await w.call(
            door,
            "batch_close",
            ticket_ids=",".join(map(str, ids)),
            resolution=resolution,
            confirm=confirm,
        )
    r = w.client.post(
        "/projects/demo/tickets/batch/close",
        json=dict(ticket_ids=ids, confirm=confirm, note=resolution),
    )
    assert r.is_success, r.text
    return r.json()


@pytest.mark.parametrize("door", ["single", "mcp", "rest"])
async def test_terminal_note_and_retry(world, door, monkeypatch):
    finish(world)

    async def close():
        if door == "single":
            return await world.call("mcp", "close", tid=2, resolution=NOTE)
        return (await batch(world, door, NOTE, True))["results"][0]

    original = snapshot(world)
    receipt = await close()
    saved = snapshot(world)
    assert NOTE in saved["description"]
    assert saved["status"] == "cancelled" and saved["closed_at"] == original["closed_at"]
    assert receipt["note_kept"] is True
    assert saved["updated_at"] > 2
    assert saved["description"].startswith("First\n\n## Closed as cancelled (")
    if door == "single":
        assert receipt["closed_as"] == "cancelled"
    await world.call("mcp", "append", tid=2, description="A later update")
    before = snapshot(world)
    monkeypatch.setattr(
        "stompy_ticketing.service.time.gmtime", lambda: (2034, 1, 1, 0, 0, 0, 6, 1, 0)
    )
    assert (await close())["note_kept"] is False
    assert snapshot(world) == before
    rows = world.query(
        "SELECT field_name,new_value,changed_by FROM ticket_history WHERE ticket_id=2 ORDER BY id"
    )
    assert len(rows) == 2 and rows[0] == dict(
        field_name="description_appended",
        new_value=saved["description"].split("\n\n", 1)[1],
        changed_by="107",
    )


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_preview_and_mixed_confirm(world, door):
    finish(world)
    before = snapshot(world)
    preview = await batch(world, door, NOTE, False, (2, 1))
    assert snapshot(world) == before
    for item in preview["results"]:
        assert not item.get("note_kept") and item["would_append_note"] is True
    assert preview["results"][0]["new_status"] == "cancelled"
    confirmed = await batch(world, door, NOTE, True, (2, 1))
    assert all(r["note_kept"] for r in confirmed["results"])
    repeated = await batch(world, door, NOTE, False)
    assert repeated["results"][0]["would_append_note"] is False
    assert (
        len(
            world.query(
                "SELECT 1 FROM ticket_history WHERE field_name='description_appended' AND strpos(new_value, '## Closed as ') = 1"
            )
        )
        == 2
    )


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_terminal_mismatch_and_same_target(world, door):
    finish(world)
    before = snapshot(world)
    for confirm in [False, True]:
        result = await batch(world, door, "done", confirm)
        assert result["failed"] == 1 and "cancelled" in result["results"][0]["error"]
        same = await batch(world, door, "cancelled", confirm)
        assert same["succeeded"] == 1 and not same["results"][0].get("note_kept")
    refused = await world.call("mcp", "close", tid=2, resolution="done")
    assert refused["success"] is False and "cancelled" in refused["message"]
    assert snapshot(world) == before


async def test_archived_append_and_close_agree(world):
    finish(world)
    await world.call("mcp", "archive", tid=2)
    archived = world.query("SELECT archived_at FROM tickets WHERE id=2")[0]["archived_at"]
    assert archived
    await world.call("mcp", "append", tid=2, description="Still archived")
    assert "Still archived" in snapshot(world)["description"]
    await world.call("mcp", "close", tid=2, resolution=NOTE)
    assert NOTE in snapshot(world)["description"]
    assert world.query("SELECT archived_at FROM tickets WHERE id=2")[0]["archived_at"] == archived


async def test_replaced_description_can_receive_the_note_again(world):
    finish(world)
    await world.call("mcp", "close", tid=2, resolution=NOTE)
    world.query("UPDATE tickets SET description='Replacement' WHERE id=2")
    receipt = await world.call("mcp", "close", tid=2, resolution=NOTE)
    assert receipt["note_kept"] is True
    assert snapshot(world)["description"].count(NOTE) == 1


def test_two_writers_commit_one_copy(world):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from stompy_ticketing import api_routes
    from stompy_ticketing.service import TicketService

    finish(world)
    ready = Barrier(2, timeout=10)

    def close():
        with api_routes._get_db_for_project("demo", require_write=True) as db:
            ready.wait()
            return TicketService().close_ticket(db, world.schema, 2, "107", NOTE).note_kept

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(close) for _ in range(2)]
        assert sorted(f.result(timeout=15) for f in results) == [False, True]
    assert snapshot(world)["description"].count(NOTE) == 1
    assert len(world.query("SELECT 1 FROM ticket_history WHERE ticket_id=2")) == 1
