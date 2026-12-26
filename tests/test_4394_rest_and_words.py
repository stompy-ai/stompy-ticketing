"""PR M: the user must be able to follow the advice on their own API."""

import pytest

from stompy_ticketing.service import TicketService, get_terminal_statuses
from tests.test_4179_audit import world  # noqa: F401


@pytest.mark.parametrize(
    "word",
    [
        "won't do",
        "won’t do",
        "wont do",
        "wont_do",
        "wont-do",
        "wontdo",
        "will not do",
        "duplicate",
        "not a bug",
        "rejected",
        "cancelled",
        "won't fix",
    ],
)
@pytest.mark.parametrize(
    "form",
    [
        "{}",
        "{}. Text",
        "{}, text",
        "{} because later",
        "{} since yesterday",
        "{} as discussed",
        "**{}:** text",
        "*{}* - later",
        "_{}_ since last month",
        "## **{}**: later",
    ],
)
def test_new_phrases(word, form):
    text = form.format(word.title())
    for kind, expected in [
        ("bug", "wont_fix"),
        ("feature", "rejected"),
        ("task", "cancelled"),
        ("decision", "decided"),
    ]:
        result, note = TicketService()._split_resolution(text, kind, get_terminal_statuses(kind))
        assert result == expected and (note == text or text.lower() == expected)


@pytest.mark.parametrize(
    "text",
    [
        "Cancelled the order: supplier closed",
        "Done with the first half",
        "Duplicate-copy count",
        "Cancelled assistance",
        "Rejected assignment",
        "not a buggy day",
        "Duplicate becauseoverlap",
    ],
)
def test_word_boundaries(text):
    assert TicketService()._split_resolution(text, "task", ["done", "cancelled"]) == (None, text)


async def test_rest_batch_hints_and_mcp_stay_separate(world):
    for _ in range(2):
        bad = world.client.post(
            "/projects/demo/tickets/batch/close",
            json={"ticket_ids": [2], "confirm": True, "reason": "Deferred: budget"},
        )
        error = bad.json()["results"][0]["error"]
        assert (
            "action=" not in error
            and "POST /projects/{p}/tickets/{id}/move" in error
            and "revisit_by" in error
        )
        mcp = await world.call("mcp", "close", tid=2, reason="Deferred: budget")
        assert 'action="move"' in mcp["message"] and "POST" not in mcp["message"]
        r = world.client.post(
            "/projects/demo/tickets/2/move", json={"status": "confirmed", "reason": "No"}
        )
        assert r.status_code == 422 and "PATCH " in r.text and "action=" not in r.text
        mcp = await world.call("mcp", "move", tid=2, status="confirmed", reason="No")
        assert 'action="append"' in mcp["message"]


@pytest.mark.parametrize("word", ["Duplicate", "Cancelled", "Canceled", "Rejected", "Declined"])
@pytest.mark.parametrize("link", ["of", "by", "door", "van"])
def test_negative_prepositions(word, link):
    text = f"{word} {link} P65-3"
    for kind, expected in [
        ("bug", "wont_fix"),
        ("feature", "rejected"),
        ("task", "cancelled"),
        ("decision", "decided"),
    ]:
        assert TicketService()._split_resolution(text, kind, get_terminal_statuses(kind)) == (
            expected,
            text,
        )


@pytest.mark.parametrize(
    "text",
    [
        "Cancelled the order at Van Eck",
        "Duplicate of",
        "Rejected bypass",
        "Cancelled by   ",
        "Not a bug of software",
    ],
)
def test_preposition_controls(text):
    assert TicketService()._split_resolution(text, "task", ["done", "cancelled"]) == (None, text)
