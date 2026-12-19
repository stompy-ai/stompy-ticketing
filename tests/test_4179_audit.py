"""Authenticated native reads through the plugin, verified on separate connections."""

import inspect
import os
import uuid
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from stompy_ticketing import api_routes
from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.schema import get_all_ticket_tables_sql
from tests.tool_response import parse_tool_response


@pytest.fixture
def world(monkeypatch):
    dsn = os.getenv("STOMPY_TICKETING_TEST_PG_DSN")
    if not dsn:
        pytest.skip("set STOMPY_TICKETING_TEST_PG_DSN for disposable PG")
    assert psycopg2.extensions.parse_dsn(dsn)["host"] in ("localhost", "127.0.0.1", "::1")
    schema = "audit_" + uuid.uuid4().hex
    ns = sql.Identifier(schema)
    w = SimpleNamespace(authorized=True, actor="107", calls=[], invalidated=Mock())

    @contextmanager
    def connect(project="demo", *, require_write=False):
        assert project == "demo"
        w.calls.append(require_write)
        with closing(psycopg2.connect(dsn, cursor_factory=RealDictCursor)) as db, db:
            with db.cursor() as cur:
                cur.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(ns))
            yield db

    def query(statement, params=()):
        with connect() as db, db.cursor() as cursor:
            cursor.execute(statement, params)
            return cursor.fetchall() if cursor.description else None

    w.query = query
    w.schema = schema
    query(sql.SQL("CREATE SCHEMA {}").format(ns))
    try:
        query("CREATE TABLE sessions (id text PRIMARY KEY)")
        query(get_all_ticket_tables_sql(schema))
        query("""ALTER TABLE tickets ADD COLUMN IF NOT EXISTS created_by text,
            ADD COLUMN IF NOT EXISTS claimed_by jsonb, ADD COLUMN IF NOT EXISTS claimed_at float8,
            ADD COLUMN IF NOT EXISTS claimed_until float8""")
        query("""CREATE TABLE IF NOT EXISTS ticket_deletions (
            ticket_id integer PRIMARY KEY, deleted_by text NOT NULL, deleted_at float8 NOT NULL,
            from_status text NOT NULL, snapshot jsonb NOT NULL)""")
        query(
            """INSERT INTO tickets (title,type,status,description,tags,metadata,created_at,updated_at,created_by)
            SELECT 'ticket '||i,'bug','triage',repeat('long',1000),'["tag"]','{"key":1}',1,2,'107'
            FROM generate_series(1,3) i"""
        )
        query("""UPDATE tickets SET claimed_by='{"user_id":"107"}', claimed_at=1,
            claimed_until=4102444800 WHERE id=1""")
        query(
            "INSERT INTO ticket_links(source_id,target_id,link_type) VALUES (1,2,'related'),(3,1,'blocks')"
        )
        query(
            "INSERT INTO ticket_context_links(ticket_id,context_label,context_version) VALUES(1,'topic','1.10')"
        )
        query("""INSERT INTO ticket_history(ticket_id,field_name,new_value,changed_by,changed_at)
            VALUES(1,'description_appended',repeat('x',2400),'person@example.invalid',1)""")
        manager = FastMCP("audit")
        for key in (
            "_get_db_for_project",
            "_resolve_schema",
            "_on_ticket_write",
            "_actor_func",
            "_history_access",
        ):
            if hasattr(api_routes, key):
                monkeypatch.setattr(api_routes, key, getattr(api_routes, key))

        def options(fn):
            result = dict(actor_func=lambda: w.actor, resolve_schema_func=lambda project: schema)
            if "history_access_func" in inspect.signature(fn).parameters:
                result["history_access_func"] = (
                    lambda project, target, conn: w.authorized and target == schema
                )
            return result

        register_ticketing_tools(
            manager,
            connect,
            lambda project: None,
            lambda project: "demo",
            **options(register_ticketing_tools),
        )
        api_routes.configure_routes(
            connect, cache_invalidator_func=w.invalidated, **options(api_routes.configure_routes)
        )
        app = FastAPI()
        app.include_router(api_routes.router)
        with TestClient(app) as client:
            w.client = client

            async def call(door, action, tid=1, **args):
                if door == "mcp":
                    return parse_tool_response(
                        await manager._tool_manager.call_tool(
                            "ticket", dict(project="demo", action=action, ticket_id=tid, **args)
                        )
                    )
                path = f"/projects/demo/tickets/{tid}"
                if action == "delete":
                    response = client.delete(path, params=args)
                elif action == "history":
                    response = client.get(path + "/history", params=args)
                else:
                    response = client.post(path + "/" + action, json=args)
                w.code = response.status_code
                data = response.json()
                return data.get("detail", data) if isinstance(data.get("detail"), dict) else data

            w.call = call
            yield w
    finally:
        query(sql.SQL("DROP SCHEMA {} CASCADE").format(ns))


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_delete_snapshot(world, door):
    w = world
    preview = await w.call(door, "delete")
    assert preview.get("action") == "preview" and preview["active_lease"]
    assert w.calls[-1] and not w.query("SELECT * FROM ticket_deletions")
    assert len(w.query("SELECT * FROM tickets")) == 3
    w.invalidated.assert_not_called()
    result = await w.call(door, "delete", confirm=True, expected_updated_at=2)
    assert result.get("action") == "deleted" and w.calls[-1]
    assert "snapshot" not in result
    assert [r["id"] for r in w.query("SELECT id FROM tickets ORDER BY id")] == [2, 3]
    for table in ("ticket_history", "ticket_links", "ticket_context_links"):
        assert not w.query(sql.SQL("SELECT * FROM {}").format(sql.Identifier(table)))
    (row,) = w.query("SELECT * FROM ticket_deletions")
    assert row["deleted_by"] == "107" and row["from_status"] == "triage" and row["deleted_at"] > 0
    snap = row["snapshot"]
    assert snap["version"] == 1 and len(snap["links"]) == 2
    assert snap["context_links"][0]["context_version"] == "1.10"
    assert snap["history"][0]["new_value"] == "x" * 2400
    ticket = snap["ticket"]
    assert ticket["tags"] == '["tag"]' and ticket["description"] == "long" * 1000
    assert ticket["claimed_by"]["user_id"] == "107" and ticket["claimed_until"] == 4102444800
    assert w.client.get("/projects/demo/tickets/1").status_code == 404
    audit = await w.call(door, "history")
    assert audit.get("deleted") is True and not w.calls[-1]
    assert audit["ticket"]["description"] == ticket["description"]
    assert "person@example.invalid" not in str(audit)
    assert "claimed_by" not in audit["ticket"]
    assert (await w.call(door, "delete", confirm=True)).get("error") == "TICKET_NOT_FOUND"
    assert w.query("SELECT * FROM ticket_deletions") == [row]


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_history_requires_owner_or_admin(world, door):
    w = world
    w.authorized = False
    for tid in (1, 999):
        assert (await w.call(door, "history", tid)).get("error") == "HISTORY_FORBIDDEN"
    w.authorized = True
    assert (await w.call(door, "history"))["deleted"] is False


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_stale_confirm_and_missing_actor(world, door):
    w = world
    assert (await w.call(door, "delete", confirm=True, expected_updated_at=1)).get(
        "error"
    ) == "CONFLICT"
    w.actor = None
    assert (await w.call(door, "delete", confirm=True)).get("error") == "ACTOR_REQUIRED"
    assert not w.query("SELECT * FROM ticket_deletions")
    assert len(w.query("SELECT * FROM tickets")) == 3


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_direct_and_reopen(world, door):
    w = world
    await w.call(door, "move", status="wont_fix")
    assert w.query("SELECT closed_at FROM tickets WHERE id=1")[0]["closed_at"]
    await w.call(door, "move", status="confirmed")
    await w.call(door, "move", status="confirmed")
    assert w.query("SELECT closed_at FROM tickets WHERE id=1")[0]["closed_at"] is None
    changes = w.query("SELECT * FROM ticket_history WHERE field_name='status' ORDER BY id")
    assert [(r["old_value"], r["new_value"], r["changed_by"]) for r in changes] == [
        ("triage", "wont_fix", "107"),
        ("wont_fix", "confirmed", "107"),
    ]


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_invalid_type_status(world, door):
    result = await world.call(door, "move", status="shipped")
    assert all(
        s in str(result)
        for s in ["shipped", "triage", "confirmed", "resolved", "wont_fix", "in_progress", "parked"]
    )
    assert not world.query("SELECT * FROM ticket_history WHERE field_name='status'")


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_valid_step_control(world, door):
    await world.call(door, "move", status="confirmed")
    assert world.query("SELECT status FROM tickets WHERE id=1")[0]["status"] == "confirmed"


async def test_close_is_one_event(world):
    await world.call("mcp", "close", resolution="fixed by a patch in PR #2123")
    rows = world.query("SELECT old_value,new_value FROM ticket_history WHERE field_name='status'")
    assert rows == [{"old_value": "triage", "new_value": "resolved"}]
    assert (
        "fixed by a patch"
        in world.query("SELECT description FROM tickets WHERE id=1")[0]["description"]
    )


def test_batch_preview_and_confirm(world):
    w = world
    w.query("UPDATE tickets SET type='task',status='backlog' WHERE id=2")
    url = "/projects/demo/tickets/batch/move"
    args = {"ticket_ids": [1, 2], "status": "wont_fix"}
    before = w.query("SELECT * FROM ticket_history")
    for confirm in [False, True]:
        result = w.client.post(url, json=dict(args, confirm=confirm)).json()
        assert (result["succeeded"], result["failed"]) == (1, 1)
        assert "wont_fix" in result["results"][1]["error"]
        if not confirm:
            assert w.query("SELECT * FROM ticket_history") == before
    assert w.query("SELECT ticket_id,new_value FROM ticket_history WHERE field_name='status'") == [
        {"ticket_id": 1, "new_value": "wont_fix"}
    ]


def test_batch_close_has_no_synthetic_steps(world):
    url = "/projects/demo/tickets/batch/close"
    assert (
        world.client.post(url, json={"ticket_ids": [1, 2], "confirm": True, "note": "Fixed in PR #2123"}).json()["succeeded"]
        == 2
    )
    assert (
        world.query("SELECT old_value,new_value FROM ticket_history WHERE field_name='status'")
        == [{"old_value": "triage", "new_value": "resolved"}] * 2
    )


async def test_note_and_status_roll_back_together(world):
    world.query("""ALTER TABLE ticket_history ADD CONSTRAINT refuse_note
        CHECK (field_name <> 'description_appended') NOT VALID""")
    await world.call("mcp", "close", resolution="this note will fail PR #2123")
    assert world.query("SELECT status FROM tickets WHERE id=1")[0]["status"] == "triage"
    assert not world.query("SELECT * FROM ticket_history WHERE field_name='status'")


def test_delete_failure_rolls_back_snapshot(world):
    world.query("CREATE TABLE blocker (ticket_id int REFERENCES tickets(id) ON DELETE RESTRICT)")
    world.query("INSERT INTO blocker VALUES (1)")
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        world.client.delete("/projects/demo/tickets/1?confirm=true")
    assert not world.query("SELECT * FROM ticket_deletions")
    assert world.query("SELECT * FROM tickets WHERE id=1")
    assert len(world.query("SELECT * FROM ticket_links")) == 2


def test_concurrent_confirms_record_once(world):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    start = Barrier(2, timeout=10)

    def confirm():
        start.wait()
        return world.client.delete("/projects/demo/tickets/1?confirm=true").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: confirm(), range(2))) == [200, 404]
    assert len(world.query("SELECT * FROM ticket_deletions")) == 1


async def test_archived_delete_and_history_paging(world):
    world.query("UPDATE tickets SET archived_at=3 WHERE id=1")
    world.query(
        "INSERT INTO ticket_history(ticket_id,field_name,changed_at) VALUES (1,'archived_at',3)"
    )
    await world.call("rest", "delete", confirm=True)
    first = await world.call("rest", "history", limit=1)
    second = await world.call("rest", "history", limit=1, offset=first["next_offset"])
    assert first["ticket"]["archived_at"] == 3
    assert len(first["history"]) == len(second["history"]) == 1
    assert first["history"][0]["id"] != second["history"][0]["id"]
    assert "next_offset" not in second


async def test_park_controls(world):
    await world.call("rest", "move", status="parked")
    assert world.code == 422
    await world.call("rest", "move", status="parked", reason="deliberate")
    assert world.code == 200
    assert world.query("SELECT new_value FROM ticket_history WHERE field_name='parked_reason'") == [
        {"new_value": "deliberate"}
    ]


def test_every_type_valid_target_and_only_those():
    from stompy_ticketing.service import STATE_MACHINES, validate_transition

    for kind, machine in STATE_MACHINES.items():
        for old in machine["transitions"]:
            for new in machine["transitions"]:
                assert validate_transition(kind, old, new, raise_on_invalid=False)
            assert not validate_transition(kind, old, "invented", raise_on_invalid=False)


async def test_move_then_delete_takes_the_committed_history(world):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    with closing(psycopg2.connect(os.environ["STOMPY_TICKETING_TEST_PG_DSN"])) as db:
        with db.cursor() as cur:
            cur.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(world.schema)))
            cur.execute("UPDATE tickets SET status='confirmed' WHERE id=1")
            cur.execute(
                "INSERT INTO ticket_history(ticket_id,field_name,old_value,new_value,changed_by,changed_at) VALUES (1,'status','triage','confirmed','108',3)"
            )
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    pending = pool.submit(
                        world.client.delete, "/projects/demo/tickets/1?confirm=true"
                    )
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and not pending.done():
                        if world.query(
                            "SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE %s",
                            ("%" + world.schema + "%",),
                        ):
                            break
                        Event().wait(0.02)
                    else:
                        pytest.fail("Delete did not wait for the in-flight write")
                finally:
                    db.commit()
                assert pending.result(timeout=10).status_code == 200
    (row,) = world.query("SELECT * FROM ticket_deletions")
    assert row["from_status"] == "confirmed"
    assert row["snapshot"]["history"][-1]["changed_by"] == "108"


async def test_move_park_from_terminal_and_reopen(world):
    world.query("UPDATE tickets SET status='resolved',closed_at=3 WHERE id=1")
    await world.call("rest", "move", status="parked", reason="after review")
    assert world.code == 200
    (row,) = world.query("SELECT closed_at,metadata::jsonb AS data FROM tickets WHERE id=1")
    assert row["closed_at"] is None and row["data"]["parked"]["reason"] == "after review"
    await world.call("rest", "move", status="in_progress")
    assert world.code == 200
    (row,) = world.query("SELECT metadata::jsonb AS data FROM tickets WHERE id=1")
    assert row["data"] == {"key": 1}


async def test_type_edit_cannot_strand_a_ticket(world):
    response = world.client.put("/projects/demo/tickets/1", json={"type": "feature"})
    assert response.status_code == 422
    assert world.query("SELECT type FROM tickets WHERE id=1")[0]["type"] == "bug"
