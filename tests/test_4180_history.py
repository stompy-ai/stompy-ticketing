"""Read back the committed history through independent disposable PG connections."""

import json
from concurrent.futures import ThreadPoolExecutor

import psycopg2
import pytest
from mcp.server.fastmcp import FastMCP

from stompy_ticketing import api_routes, leases
from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.ticket_transition import read_current
from tests.test_4179_audit import world  # noqa: F401
from tests.tool_response import parse_tool_response


@pytest.fixture
def audit(world):
    w = world
    w.connect = api_routes._get_db_for_project
    w.query("UPDATE tickets SET status='confirmed',assignee='dev' WHERE id=2")
    manager = FastMCP("links")
    register_ticketing_tools(
        manager,
        w.connect,
        lambda project: None,
        lambda project: "demo",
        actor_func=lambda: w.actor,
        resolve_schema_func=lambda project: w.schema,
    )

    async def link(door, tid, **args):
        remove = "link_id" in args
        if door == "mcp":
            return parse_tool_response(
                await manager._tool_manager.call_tool(
                    "ticket_link",
                    dict(
                        project="demo", ticket_id=tid, action="remove" if remove else "add", **args
                    ),
                )
            )
        path = f"/projects/demo/tickets/{tid}/links"
        res = (
            w.client.delete(f"{path}/{args['link_id']}")
            if remove
            else w.client.post(path, json=args)
        )
        return res.json() if res.content else {}

    w.link = link
    w.events = lambda: w.query("SELECT * FROM ticket_history WHERE id>1 ORDER BY id")
    return w


async def test_created(audit):
    w = audit
    result = await w.call("mcp", "create", tid=None, title="new task")
    assert result["ticket"]["id"] == 4, result
    (row,) = w.events()
    assert (row["ticket_id"], row["field_name"], row["changed_by"]) == (4, "created", "107")
    assert row["new_value"] == w.query("SELECT status FROM tickets WHERE id=4")[0]["status"]


@pytest.mark.parametrize("door", ["rest", "mcp"])
@pytest.mark.parametrize("kind", ["ticket", "context"])
@pytest.mark.parametrize("operation", ["link", "unlink"])
async def test_edges(audit, door, kind, operation):
    w = audit
    context = kind == "context"
    if operation == "link":
        args = (
            dict(context_label="guide", context_version="1.2", link_type="requires")
            if context
            else dict(target_id=3, link_type="blocks")
        )
        tid = 2
    else:
        tid = 1 if context else 2
        if context:
            w.query("DELETE FROM ticket_links WHERE id=1")
        args = dict(link_id=1)
    result = await w.link(door, tid, **args)
    assert "error" not in result and "detail" not in result, result
    rows = w.events()
    ids = [tid] if context else ([2, 3] if operation == "link" else [1, 2])
    assert [r["ticket_id"] for r in rows] == ids
    for r in rows:
        assert (r["changed_by"], r["field_name"]) == ("107", kind + "_link")
        edge = json.loads(r["new_value" if operation == "link" else "old_value"])
        assert edge["id"] and edge["link_type"]
        if context:
            assert edge["context_label"] == ("guide" if operation == "link" else "topic")
        else:
            assert [edge["source_id"], edge["target_id"]] == ids
    await w.link(door, tid, **args)
    assert w.events() == rows


@pytest.mark.parametrize(
    "op", ["claim", "claim_next", "renew", "release", "takeover", "takeover_next"]
)
async def test_lease(audit, op):
    w = audit
    holder = leases.holder_identity("107", "private-worker")
    if op not in ("claim", "claim_next"):
        previous = dict(holder, account_id=108) if op.startswith("takeover") else holder
        w.query(
            "UPDATE tickets SET claimed_by=%s,claimed_at=1,claimed_until=%s WHERE id=2",
            (json.dumps(previous), 10 if op.startswith("takeover") else 100),
        )
    with w.connect() as db:
        if op.endswith("next"):
            assert leases.claim_next(db, w.schema, "dev", holder, now=10)["id"] == 2
        elif op == "release":
            assert leases.release(db, w.schema, 2, holder, now=10)[1]
            assert not leases.release(db, w.schema, 2, holder, now=11)[1]
        else:
            leases.claim(db, w.schema, 2, holder, now=10)
    (row,) = w.events()
    assert (row["ticket_id"], row["field_name"], row["changed_by"]) == (2, "lease", "107")
    assert row["old_value"] == (
        "expired"
        if op.startswith("takeover")
        else "claimed" if op in ("renew", "release") else None
    )
    assert row["new_value"] == {"renew": "renewed", "release": "released"}.get(op, "claimed")
    assert "private-worker" not in str(row)


@pytest.mark.parametrize("door", ["rest", "mcp"])
@pytest.mark.parametrize("deleted", [False, True])
async def test_private_history(audit, door, deleted):
    if deleted:
        await audit.call(door, "delete", confirm=True)
    data = await audit.call(door, "history")
    assert "person@example.invalid" not in str(data)
    assert not {"claimed_at", "claimed_until", "claimed_by"}.intersection(data["ticket"])


@pytest.mark.parametrize("door", ["rest", "mcp"])
@pytest.mark.parametrize("remove", [False, True])
async def test_missing_link_actor(audit, door, remove):
    audit.actor = None
    args = {"link_id": 1} if remove else {"target_id": 3}
    result = await audit.link(door, 2, **args)
    assert "ACTOR_REQUIRED" in str(result)
    assert [r["id"] for r in audit.query("SELECT id FROM ticket_links ORDER BY id")] == [1, 2]
    assert not audit.events()


async def test_missing_create_actor(audit):
    audit.actor = None
    assert "ACTOR_REQUIRED" in str(await audit.call("mcp", "create", tid=None, title="missing"))
    assert not audit.query("SELECT id FROM tickets WHERE id>3")


def test_locked_read(audit):
    with audit.connect() as db, audit.connect() as other:
        assert read_current(db.cursor(), audit.schema, 2)["id"] == 2
        with pytest.raises(psycopg2.errors.LockNotAvailable):
            other.cursor().execute("SELECT id FROM tickets WHERE id=2 FOR UPDATE NOWAIT")
        other.rollback()
    assert not audit.events()


@pytest.mark.parametrize("op", ["create", "link", "unlink", "claim", "release"])
async def test_atomic(audit, op):
    w = audit
    holder = leases.holder_identity("107")
    if op == "release":
        w.query(
            "UPDATE tickets SET claimed_by=%s,claimed_until=20 WHERE id=2", (json.dumps(holder),)
        )
    w.query("ALTER TABLE ticket_history ADD CONSTRAINT reject_new CHECK(id=1)")
    if op == "create":
        await w.call("mcp", "create", tid=None, title="rollback")
        assert not w.query("SELECT id FROM tickets WHERE id>3")
    elif op in ("link", "unlink"):
        await w.link("mcp", 2, **({"link_id": 1} if op == "unlink" else {"target_id": 3}))
        assert [r["id"] for r in w.query("SELECT id FROM ticket_links ORDER BY id")] == [1, 2]
    else:
        with w.connect() as db, pytest.raises(psycopg2.errors.CheckViolation):
            getattr(leases, op)(db, w.schema, 2, holder, now=10)
        assert w.query("SELECT claimed_until FROM tickets WHERE id=2")[0]["claimed_until"] == (
            20 if op == "release" else None
        )
    assert not w.events()


def test_single_claim(audit):
    def attempt(actor):
        with audit.connect() as db:
            return leases.claim_next(db, audit.schema, "dev", leases.holder_identity(actor), now=10)

    with ThreadPoolExecutor(2) as pool:
        (winner,) = filter(None, pool.map(attempt, ["107", "108"]))
    (event,) = audit.events()
    assert event["changed_by"] == str(winner["claimed_by"]["account_id"])
    with audit.connect() as db, pytest.raises(leases.LeaseRefused):
        leases.claim(db, audit.schema, 2, leases.holder_identity(109), now=11)
    assert audit.events() == [event]


def test_single_unlink(audit):
    from stompy_ticketing.service import TicketService

    def attempt(actor):
        with audit.connect() as db:
            return TicketService().remove_link(db, audit.schema, 1, ticket_id=2, changed_by=actor)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ["107", "108"]))
    assert sorted(results) == [False, True]
    assert [(r["ticket_id"], r["changed_by"]) for r in audit.events()] == [
        (tid, str(107 + results.index(True))) for tid in (1, 2)
    ]


async def test_read_only(audit):
    assert (await audit.call("mcp", "create", tid=None, title="preview", dry_run=True))[
        "action"
    ] == "dry_run"
    assert (await audit.call("rest", "delete"))["action"] == "preview"
    audit.authorized = False
    for door in ("rest", "mcp"):
        assert (await audit.call(door, "history"))["error"] == "HISTORY_FORBIDDEN"
    assert not audit.events()
    assert not audit.query("SELECT id FROM tickets WHERE id>3")


async def test_lease_actor(audit):
    audit.actor = None
    assert "ACTOR_REQUIRED" in str(await audit.call("mcp", "claim", 2, agent_label="107"))
    assert not audit.events()
    assert audit.query("SELECT claimed_by FROM tickets WHERE id=2")[0]["claimed_by"] is None


async def test_lease_history_via_mcp(audit):
    await audit.call("mcp", "claim", 2, agent_label="private-worker")
    (row,) = audit.events()
    assert row["changed_by"] == "107"
    for door in ("mcp", "rest"):
        history = await audit.call(door, "history", 2)
        assert history["history"][0]["new_value"] == "claimed"
        assert "private-worker" not in str(history)
    assert audit.events() == [row]


@pytest.mark.parametrize("operation", ["claim", "claim_next", "release"])
def test_holder_without_account_never_writes(operation):
    from unittest.mock import Mock
    from stompy_ticketing.ticket_audit import AuditRefusal

    db = Mock()
    with pytest.raises(AuditRefusal) as error:
        getattr(leases, operation)(
            db, "demo", "dev" if operation == "claim_next" else 2, {"agent_label": "107"}
        )
    assert error.value.code == "ACTOR_REQUIRED"
    db.cursor.assert_not_called()
