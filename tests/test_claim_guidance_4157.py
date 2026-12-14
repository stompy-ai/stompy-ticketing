"""Claim refusals must describe a legal route in this ticket's own vocabulary."""

from contextlib import contextmanager

import pytest

from stompy_ticketing import leases, mcp_tools
from tests.test_mcp_tools import _make_mock_mcp, _parse
from tests.test_service import FIXED_TIME, _make_ticket_row, _mock_conn_and_cursor


def refused(kind, status, **fields):
    conn, cur = _mock_conn_and_cursor()
    cur.fetchone.side_effect = [
        None,
        _make_ticket_row(id=2, type=kind, status=status, **fields),
    ]
    with pytest.raises(leases.LeaseRefused) as exc:
        leases.claim(conn, "project", 2, leases.holder_identity(51), now=FIXED_TIME)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    assert exc.value.reason == "not_claimable_status"
    result = exc.value.payload()
    assert result["error"] == "LEASE_NOT_CLAIMABLE"
    return result


@pytest.mark.parametrize(
    "kind,status,eligible,moves",
    [
        ("task", "done", ["backlog", "in_progress"], ["backlog"]),
        ("bug", "triage", ["confirmed", "in_progress"], ["confirmed"]),
        ("bug", "resolved", ["confirmed", "in_progress"], ["triage", "confirmed"]),
        ("feature", "proposed", ["approved", "in_progress"], ["approved"]),
        ("decision", "deferred", ["open"], ["open"]),
    ],
)
def test_claim_refusal_names_status_and_legal_moves(kind, status, eligible, moves):
    result = refused(kind, status)
    assert result["current_status"] == status
    assert result["claimable_statuses"] == eligible
    message = result["message"]
    assert f"Ticket #2 is in {status}" in message
    assert ", ".join(eligible) in message
    assert message.count("ticket move") == len(moves)
    for target in moves:
        _, command, message = message.partition(f"ticket move 2 --status {target}")
        assert command


def test_claim_guidance_follows_the_sql_allowlist(monkeypatch):
    monkeypatch.setattr(leases, "CLAIM_STATUSES", ("in_progress",))
    result = refused("task", "backlog")
    assert result["claimable_statuses"] == ["in_progress"]
    assert "ticket move 2 --status in_progress" in result["message"]


def test_archive_requires_restore_before_move():
    message = refused("bug", "triage", archived_at=FIXED_TIME)["message"]
    assert message.index("ticket unarchive 2") < message.index(
        "ticket move 2 --status confirmed"
    )


def test_claim_race_keeps_retry_advice_without_a_spurious_move():
    result = refused("task", "backlog")
    assert "re-read and retry" in result["message"]
    assert "ticket move" not in result["message"]
    assert result["current_status"] == "backlog"
    assert result["claimable_statuses"] == ["backlog", "in_progress"]


@pytest.mark.asyncio
async def test_mcp_claim_refusal_exposes_same_fields(monkeypatch):
    conn, cur = _mock_conn_and_cursor()
    cur.fetchone.side_effect = [
        None,
        _make_ticket_row(id=2, type="bug", status="triage"),
    ]
    monkeypatch.setattr(leases, "_now", lambda: FIXED_TIME)

    @contextmanager
    def database(project, *, require_write):
        assert require_write
        yield conn

    mcp = _make_mock_mcp()
    mcp_tools.register_ticketing_tools(
        mcp, database, lambda p: None, lambda p: p, actor_func=lambda: "51"
    )
    result = _parse(
        await mcp._registered_tools["ticket"](
            action="claim", project="project", ticket_id=2, agent_label="Astra"
        )
    )
    assert result["success"] is False
    assert result["current_status"] == "triage"
    assert result == {"success": False, **refused("bug", "triage")}
