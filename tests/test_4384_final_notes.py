"""PR K: real writes and literal follow-ups on independent connections."""

import pytest

from tests.test_4179_audit import world  # noqa: F401


def stored(world, tid=2):
    return world.query("SELECT status,description FROM tickets WHERE id=%s", (tid,))[0]


@pytest.mark.parametrize(
    "fields,final,text",
    [
        ({"resolution": "wont_fix", "reason": "Too costly"}, "wont_fix", "Too costly"),
        ({"status": "WONT_FIX", "note": "No budget"}, "wont_fix", "No budget"),
        ({"resolution": "wont_fix: Too costly"}, "wont_fix", "wont_fix: Too costly"),
        ({"reason": "WONT_FIX — Too costly"}, "wont_fix", "WONT_FIX — Too costly"),
        ({"note": "wont_fix\nToo costly"}, "wont_fix", "wont_fix\nToo costly"),
        ({"resolution": "wont_fix - outside scope"}, "wont_fix", "wont_fix - outside scope"),
        ({"resolution": "cancelled the order"}, "resolved", "cancelled the order"),
        ({"reason": "done with the first half"}, "resolved", "done with the first half"),
        (
            {"resolution": "wont_fix", "status": "WONT_FIX", "reason": "OK", "note": "OK"},
            "wont_fix",
            "OK",
        ),
    ],
)
async def test_natural_close(world, fields, final, text):
    for _ in range(2):
        result = await world.call("mcp", "close", tid=2, **fields)
        assert result.get("closed_as") == final and result["note_kept"], result
        row = stored(world)
        assert row["status"] == final and row["description"].count(text) == 1
        assert f"Closed as {final}" in row["description"]


@pytest.mark.parametrize("action", ["batch_close", "batch_move"])
@pytest.mark.parametrize("door", ["rest", "mcp"])
async def test_mixed_types_preview_then_confirm(world, action, door):
    world.query("UPDATE tickets SET type='task',status='backlog' WHERE id=3")
    for confirm in [False, True]:
        args = dict(status="wont_fix", reason="No funding", confirm=confirm)
        if door == "rest":
            resp = world.client.post(
                "/projects/demo/tickets/" + action.replace("_", "/"),
                json=dict(ticket_ids=[2, 3], **args),
            )
            assert resp.status_code == 200, resp.text
            result = resp.json()
        else:
            result = await world.call("mcp", action, ticket_ids="2,3", **args)
        assert result.get("succeeded") == result.get("failed") == 1, result
        good, bad = result["results"]
        assert good["new_status"] == "wont_fix"
        if confirm:
            assert good["closed_as"] == "wont_fix" and good["note_kept"]
        else:
            assert good["would_append_note"] and not good.get("note_kept")
        assert "cancelled" in bad["error"] and "done" in bad["error"]
        assert (
            stored(world, 3)["status"] == "backlog"
            and "No funding" not in stored(world, 3)["description"]
        )
        assert ("No funding" in stored(world)["description"]) == confirm


@pytest.mark.parametrize(
    "fields, words",
    [
        ({"resolution": "resolved", "status": "wont_fix"}, ("resolution", "status")),
        ({"status": "triage"}, ("resolved", "wont_fix")),
        ({"status": "nonsense"}, ("resolved", "wont_fix")),
        ({"resolution": "wont_fix", "reason": "secret1", "note": "secret2"}, ("reason", "note")),
    ],
)
async def test_refusal_then_follow_close_hint(world, fields, words):
    before = stored(world)
    result = await world.call("mcp", "close", tid=2, **fields)
    assert result.get("success") is False and all(w in result["message"] for w in words), result
    assert "secret" not in str(result) and stored(world) == before
    saved = await world.call("mcp", "close", tid=2, status="wont_fix", reason="combined reasons")
    assert saved["closed_as"] == "wont_fix" and saved["note_kept"]


async def test_follow_update_hint(world):
    world.query("UPDATE tickets SET status='in_progress' WHERE id=2")
    for key, value in [("title", "New name"), ("type", "task")]:
        result = await world.call("mcp", "append", tid=2, description="Next", **{key: value})
        assert "update" in result["message"] and key in result["message"], result
        await world.call("mcp", "update", tid=2, **{key: value})
        assert world.query("SELECT title,type FROM tickets WHERE id=2")[0][key] == value
    await world.call("mcp", "append", tid=2, description="Next")
    assert "Next" in stored(world)["description"]
    result = await world.call("mcp", "close", tid=2, status="cancelled", reason="New list")
    assert result["closed_as"] == "cancelled" and result["note_kept"]


@pytest.mark.parametrize(
    "key,value,follow,target",
    [
        ("title", "Fresh title", "update", "triage"),
        ("type", "task", "update", "in_progress"),
        ("priority", "high", "update", "triage"),
        ("tags", "green", "update", "triage"),
        ("assignee", "astra", "update", "triage"),
        ("status", "confirmed", "move", "confirmed"),
        ("revisit_by", "2032-04-04", "move", "parked"),
        ("resolution", "wont_fix", "close", "wont_fix"),
        ("description", "Explanation", "append", "triage"),
        ("reason", "Explanation", "append", "triage"),
        ("note", "Explanation", "append", "triage"),
    ],
)
async def test_every_unused_argument_points_to_a_working_call(world, key, value, follow, target):
    from stompy_ticketing.ticket_text import TEXT_FIELDS, TICKET_READ_ACTIONS

    if key == "type":
        world.query("UPDATE tickets SET status='in_progress' WHERE id=2")
    before = stored(world)
    for action, accepted in TEXT_FIELDS.items():
        if action in TICKET_READ_ACTIONS or key in accepted:
            continue
        result = await world.call("mcp", action, tid=2, **{key: value})
        assert result["success"] is False and f'action="{follow}"' in result["message"], (
            action,
            result,
        )
        assert stored(world) == before
    fields = {key: value}
    if follow == "append":
        fields = {"description": value}
    if key == "revisit_by":
        fields.update(status="parked", reason="Later")
    result = await world.call("mcp", follow, tid=2, **fields)
    row = world.query("SELECT * FROM tickets WHERE id=2")[0]
    assert row["status"] == target, result
    column = {
        "resolution": "status",
        "revisit_by": "metadata",
        "note": "description",
        "reason": "description",
    }.get(key, key)
    assert value in str(row[column]), result


async def test_follow_nonpark_recovery(world):
    bad = await world.call("mcp", "move", tid=2, status="confirmed", reason="Evidence")
    assert (
        bad["error"] == "PARK_ARGUMENT"
        and "Pass reason" not in str(bad)
        and "append" in bad["message"]
    )
    await world.call("mcp", "append", tid=2, description="Evidence")
    await world.call("mcp", "move", tid=2, status="confirmed")
    assert stored(world)["status"] == "confirmed" and "Evidence" in stored(world)["description"]


async def test_decided_case_and_already_terminal_move(world):
    world.query("UPDATE tickets SET type='decision',status='open' WHERE id=2")
    await world.call("mcp", "close", tid=2, resolution="Decided")
    assert stored(world)["status"] == "decided"
    for _ in range(2):
        result = await world.call("mcp", "move", tid=2, status="decided", note="Budget vote")
        assert result["closed_as"] == "decided" and result["note_kept"]
    assert stored(world)["description"].count("Budget vote") == 1


def test_long_final_move_note_refused_before_transition(world):
    before = stored(world)
    response = world.client.post(
        "/projects/demo/tickets/2/move", json={"status": "resolved", "note": "x" * 21000}
    )
    assert response.status_code == 422 and "shorten" in response.text
    assert stored(world) == before


@pytest.mark.parametrize(
    "kind,text,explicit,target",
    [
        ("bug", "Done: replaced the cable", {}, "resolved"),
        ("feature", "Done - live since Monday", {}, "shipped"),
        ("task", "Resolved: the supplier called back", {}, "done"),
        ("decision", "Resolved: we go with oak", {}, "decided"),
        ("bug", "Done: replaced the cable", {"status": "resolved"}, "resolved"),
        ("task", "Shipped: order 14 left today", {"status": "done"}, "done"),
        ("feature", "Done: discussed with Ines", {"resolution": "rejected"}, "rejected"),
        ("bug", "Cancelled: duplicate of 12", {}, "wont_fix"),
        ("bug", "Shipped-to-customer list was wrong", {}, "resolved"),
        ("bug", "wont fix - too costly", {}, "wont_fix"),
        ("task", "Won't fix: too costly", {}, "cancelled"),
        ("bug", "won’t fix: too costly", {}, "wont_fix"),
        ("decision", "Deferred: not now", {}, "deferred"),
        ("feature", "Rejected— too costly", {}, "rejected"),
        ("bug", "Resolved : not necessary", {"status": "wont_fix"}, "wont_fix"),
        ("decision", "Canceled: duplicate", {"status": "decided"}, "decided"),
        ("feature", "Done with the first half", {}, "shipped"),
    ],
)
async def test_review_calls(world, kind, text, explicit, target):
    initial = {"task": "backlog", "bug": "triage", "feature": "proposed", "decision": "open"}[kind]
    world.query("UPDATE tickets SET type=%s,status=%s WHERE id=2", (kind, initial))
    args = dict(reason=text, **explicit) if explicit else dict(resolution=text)
    result = await world.call("mcp", "close", tid=2, **args)
    assert result.get("closed_as") == target and result["note_kept"], result
    row = stored(world)
    assert row["status"] == target and row["description"].count(text) == 1


@pytest.mark.parametrize("door", ["rest", "mcp"])
async def test_mixed_prefix_preview_and_write(world, door):
    world.query("UPDATE tickets SET type='task',status='backlog' WHERE id=1")
    world.query("UPDATE tickets SET type='decision',status='open' WHERE id=3")
    for confirm in [False, True]:
        fields = dict(reason="Cancelled: duplicate", confirm=confirm)
        if door == "rest":
            result = world.client.post(
                "/projects/demo/tickets/batch/close", json=dict(ticket_ids=[1, 2, 3], **fields)
            ).json()
        else:
            result = await world.call("mcp", "batch_close", ticket_ids="1,2,3", **fields)
        one, two, three = result["results"]
        assert (one["new_status"], two["new_status"]) == ("cancelled", "wont_fix")
        assert not three["success"] and "decided" in three["error"]
        for tid, target in [(1, "cancelled"), (2, "wont_fix"), (3, "open")]:
            row = stored(world, tid)
            assert ("Cancelled: duplicate" in row["description"]) == (confirm and tid != 3)
            if confirm:
                assert row["status"] == target
