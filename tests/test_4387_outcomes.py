"""STOMPY-4387/4388: whole words, prefixes and real refusal recovery."""

from itertools import product

import pytest

from stompy_ticketing.service import TicketService, get_terminal_statuses
from tests.test_4179_audit import world  # noqa: F401

KINDS = {
    "bug": ("triage", "resolved", "wont_fix"),
    "task": ("backlog", "done", "cancelled"),
    "decision": ("open", "decided", "deferred"),
    "feature": ("proposed", "shipped", "rejected"),
}


@pytest.mark.parametrize("kind", KINDS)
def test_spelling_variants(kind):
    service = TicketService()
    for stem, separator, suffix in product(
        ["won't", "won’t", "wont", "will not", "will_not", "will-not"],
        [" ", "-", "_", ""],
        ["", ".", "!", ":", ": costly", " - costly", "\ncostly"],
    ):
        text = f"  {stem}{separator}fix{suffix}  ".upper()
        status, note = service._split_resolution(text, kind, get_terminal_statuses(kind))
        assert status == ("decided" if kind == "decision" else KINDS[kind][2]), text
        if status != text.strip().lower():
            assert note.strip() == text.strip()


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("field", ["reason", "note", "resolution"])
async def test_bare_words_and_mixed_case(world, kind, field):
    initial, positive, negative = KINDS[kind]
    for word in ["Won't fix", "Won’t fix!", "Canceled", "Declined.", "Rejected: no replicas"]:
        world.query(
            "UPDATE tickets SET type=%s,status=%s,description='' WHERE id=2", (kind, initial)
        )
        result = await world.call("mcp", "close", tid=2, **{field: word})
        expected = positive if kind == "decision" else negative
        assert result.get("closed_as") == expected and result["note_kept"], result
        row = world.query("SELECT status,description FROM tickets WHERE id=2")[0]
        assert row["status"] == expected and row["description"].endswith("\n" + word)


@pytest.mark.parametrize("kind", KINDS)
async def test_invalid_status_retry_each_valid_status_and_park(world, kind):
    initial, positive, negative = KINDS[kind]
    wrong = "wont_fix" if kind != "bug" else "done"
    for fields in [dict(status=wrong, reason="Deferred"), dict(status="unknown")] + (
        [dict(resolution="deferred"), dict(reason="Deferred: later")] if kind != "decision" else []
    ):
        for target in [positive, negative, "parked"]:
            world.query(
                "UPDATE tickets SET type=%s,status=%s,description='' WHERE id=2", (kind, initial)
            )
            bad = await world.call("mcp", "close", tid=2, **fields)
            assert bad.get("success") is False, bad
            message = bad["message"]
            assert "write a sentence" not in message and all(
                x in message for x in (positive, negative, "status", "reason")
            )
            assert world.query("SELECT status,description FROM tickets WHERE id=2") == [
                dict(status=initial, description="")
            ]
            reason = fields.get("reason", fields.get("resolution", wrong))
            if target == "parked":
                if "parked" not in message:
                    continue
                await world.call(
                    "mcp", "move", tid=2, status=target, reason=reason, revisit_by="2031-02-01"
                )
            else:
                saved = await world.call("mcp", "close", tid=2, status=target, reason=reason)
                assert saved["closed_as"] == target and saved["note_kept"]
            row = world.query("SELECT status,description,metadata FROM tickets WHERE id=2")[0]
            assert row["status"] == target and reason in str(
                row["metadata" if target == "parked" else "description"]
            )


async def test_finished_status_hint(world):
    await world.call("mcp", "close", tid=2, status="resolved")
    refused = await world.call("mcp", "close", tid=2, status="wont_fix")
    assert "move" in refused["message"]
    await world.call("mcp", "move", tid=2, status="wont_fix")
    assert world.query("SELECT status FROM tickets WHERE id=2") == [dict(status="wont_fix")]


@pytest.mark.parametrize("reason", ["Won't fix", "Too costly"])
async def test_alias_with_a_reason_keeps_each_text_once(world, reason):
    result = await world.call("mcp", "close", tid=2, resolution="Won't fix", reason=reason)
    assert result["closed_as"] == "wont_fix" and result["note_kept"]
    text = world.query("SELECT description FROM tickets WHERE id=2")[0]["description"]
    assert text.count("Won't fix") == text.count(reason) == 1
