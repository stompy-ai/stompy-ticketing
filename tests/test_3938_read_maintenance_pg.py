"""Disposable PostgreSQL: every plugin read preserves data and its result."""

import hashlib
import os
from contextlib import closing, contextmanager
from types import SimpleNamespace

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from stompy_ticketing import api_routes, service
from stompy_ticketing.mcp_tools import register_ticketing_tools
from stompy_ticketing.schema import get_all_ticket_tables_sql
from tests.tool_response import parse_tool_response

FIXED_TIME = 1700000000.0
DSN = os.environ.get("STOMPY_TICKETING_TEST_PG_DSN") or os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="explicit disposable PostgreSQL required")


@pytest.fixture
def native(monkeypatch, request):
    target = psycopg2.extensions.parse_dsn(DSN)
    assert target.get("host") in {"127.0.0.1", "localhost", "::1"}
    assert target.get("dbname") == "laddertest" or target.get("dbname", "").startswith("test_3938_")
    # Process-local infrastructure identity keeps concurrent proof runs isolated.
    schema = f"astra_3938_{os.getpid()}_" + hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:16]
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: FIXED_TIME))

    @contextmanager
    def connection(project=None, *, require_write=False):
        assert project == schema
        with closing(psycopg2.connect(DSN, cursor_factory=RealDictCursor)) as conn:
            yield conn
            conn.commit()

    def snapshot():
        with connection(schema) as conn, conn.cursor() as cur:
            result = {}
            for table in ("tickets", "ticket_history"):
                cur.execute(
                    sql.SQL("SELECT row_to_json(t) AS row FROM {}.{} t ORDER BY id").format(
                        sql.Identifier(schema), sql.Identifier(table)
                    )
                )
                result[table] = [row["row"] for row in cur.fetchall()]
            return result

    # Refuse an existing schema rather than dropping anything this fixture did not create.
    created = False
    try:
        with closing(psycopg2.connect(DSN)) as conn, conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database()")
                assert cur.fetchone()[0] == target["dbname"]
                cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
                created = True
                cur.execute(sql.SQL("CREATE TABLE {}.sessions(id text PRIMARY KEY)").format(sql.Identifier(schema)))
                cur.execute(get_all_ticket_tables_sql(schema))
                cur.execute(sql.SQL("ALTER TABLE {}.tickets ADD created_by text").format(sql.Identifier(schema)))
                for title, status, closed, archived in (
                    ("needle stale", "resolved", 1.0, None),
                    ("needle needle needle live", "triage", None, None),
                    ("needle active old", "triage", 1.0, None),
                    ("needle recent closed", "resolved", FIXED_TIME, None),
                    ("needle archived", "resolved", 1.0, FIXED_TIME),
                    ("needle boundary", "resolved", FIXED_TIME - 1_209_600, None),
                    ("needle boundary old", "resolved", FIXED_TIME - 1_209_600 - 1, None),
                ):
                    cur.execute(
                        sql.SQL(
                            "INSERT INTO {}.tickets(title,type,status,created_at,updated_at,"
                            "closed_at,archived_at) VALUES (%s,%s,%s,%s,%s,%s,%s)"
                        ).format(sql.Identifier(schema)),
                        (title, "bug", status, FIXED_TIME, FIXED_TIME, closed, archived),
                    )
                cur.execute(
                    sql.SQL("UPDATE {}.tickets SET content_tsvector=NULL WHERE title=%s").format(sql.Identifier(schema)),
                    ("needle needle needle live",),
                )
        before = snapshot()
        assert len(before["tickets"]) == 7 and before["ticket_history"] == []
        assert before["tickets"][1]["content_tsvector"] is None
        identity = SimpleNamespace(actor=None)
        manager = FastMCP("3938-native-maintenance")
        register_ticketing_tools(
            manager, connection, lambda project: None, lambda project: project,
            resolve_schema_func=lambda project: project, actor_func=lambda: identity.actor,
        )
        for name in ("_get_db_for_project", "_resolve_schema", "_on_ticket_write", "_actor_func"):
            monkeypatch.setattr(api_routes, name, getattr(api_routes, name))
        api_routes.configure_routes(connection, lambda project: project)
        app = FastAPI()
        app.include_router(api_routes.router)
        with TestClient(app) as client:
            yield SimpleNamespace(
                schema=schema, manager=manager, client=client, before=before, identity=identity,
                snapshot=snapshot, connection=connection,
            )
    finally:
        if created:
            with closing(psycopg2.connect(DSN)) as conn, conn:
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
                    cur.execute("SELECT COUNT(*) FROM pg_namespace WHERE nspname=%s", (schema,))
                    assert cur.fetchone()[0] == 0


async def read(native, door, operation, include_archived=False):
    arguments = {"include_archived": include_archived}
    if operation == "board":
        arguments["include_terminal"] = True
    if operation == "search":
        arguments["query"] = "needle"
    if door == "rest":
        response = native.client.get(
            f"/projects/{native.schema}/tickets/{operation}", params=arguments
        )
        assert response.status_code == 200, response.text
        return response.json()
    tool = {"list": "ticket_read", "legacy_list": "ticket", "board": "ticket_board", "search": "ticket_search"}[operation]
    if operation in {"list", "legacy_list"}:
        arguments["action"] = "list"
    response = await native.manager.call_tool(tool, {"project": native.schema, **arguments})
    blocks = response[0] if isinstance(response, tuple) else response
    payload = parse_tool_response(blocks[0].text)
    assert not payload.get("error"), payload
    return payload


@pytest.mark.asyncio
@pytest.mark.parametrize("door,operation", [
    ("mcp", "list"), ("mcp", "legacy_list"), ("mcp", "board"),
    ("mcp", "search"), ("rest", "board"), ("rest", "search"),
])
async def test_native_read_changes_no_ticket_or_history_and_preserves_premaintenance_result(native, door, operation):
    payload = await read(native, door, operation)
    assert native.snapshot() == native.before
    rows = ([r for column in payload["columns"] for r in column["tickets"]]
            if operation == "board" else payload["tickets"])
    assert {row["id"] for row in rows} == {2, 3, 4, 6}
    if operation == "board":
        assert payload["archived_count"] == 3 and payload["total"] == 4
    # Old reads ran these two operations before selecting. Run the same
    # physical maintenance explicitly, then compare the complete response.
    with native.connection(native.schema, require_write=True) as conn:
        assert service.TicketService().archive_stale_tickets(conn, native.schema) == 2
        assert service.TicketService()._backfill_null_tsvectors(conn, native.schema) == 1
    maintained = native.snapshot()
    assert maintained["tickets"][0]["archived_at"] == 1_209_601.0
    assert maintained["tickets"][1]["content_tsvector"] is not None
    assert len(maintained["ticket_history"]) == 2
    assert await read(native, door, operation) == payload
    assert native.snapshot() == maintained


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_native_successful_write_runs_physical_archive_and_backfill(native, door):
    if door == "mcp":
        native.identity.actor = "107"
        response = await native.manager.call_tool("ticket", {
            "action": "create", "project": native.schema, "title": "3938 write control",
        })
        blocks = response[0] if isinstance(response, tuple) else response
        assert not parse_tool_response(blocks[0].text).get("error"), blocks
    else:
        response = native.client.put(
            f"/projects/{native.schema}/tickets/4", json={"title": "3938 write control"}
        )
        assert response.status_code == 200, response.text
    after = native.snapshot()
    assert any(row["title"] == "3938 write control" for row in after["tickets"])
    assert after["tickets"][0]["archived_at"] == 1_209_601.0
    assert after["tickets"][0]["updated_at"] == native.before["tickets"][0]["updated_at"]
    assert after["tickets"][1]["content_tsvector"] is not None
    assert [(row["ticket_id"], row["changed_by"]) for row in after["ticket_history"]
            if row["field_name"] == "archived_at"] == [
                (1, "system:auto_archive"), (7, "system:auto_archive")
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("door,operation", [
    ("mcp", "list"), ("mcp", "legacy_list"), ("mcp", "board"),
    ("mcp", "search"), ("rest", "board"), ("rest", "search"),
])
async def test_native_include_archived_projects_the_same_deadline_as_physical_sweep(native, door, operation):
    payload = await read(native, door, operation, include_archived=True)
    assert native.snapshot() == native.before
    rows = ([r for column in payload["columns"] for r in column["tickets"]]
            if operation == "board" else payload["tickets"])
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == set(range(1, 8))
    assert by_id[1]["archived_at"] == 1_209_601.0
    assert by_id[7]["archived_at"] == FIXED_TIME - 1
    assert by_id[5]["archived_at"] == FIXED_TIME  # explicit stored archival wins
    assert by_id[6].get("archived_at") is None  # exact strict cutoff, not yet expired
    with native.connection(native.schema, require_write=True) as conn:
        assert service.TicketService().archive_stale_tickets(conn, native.schema) == 2
        assert service.TicketService()._backfill_null_tsvectors(conn, native.schema) == 1
    after = native.snapshot()
    assert after["tickets"][0]["archived_at"] == by_id[1]["archived_at"]
    assert after["tickets"][6]["archived_at"] == by_id[7]["archived_at"]
    observed = await read(native, door, operation, include_archived=True)
    observed_rows = ([r for column in observed["columns"] for r in column["tickets"]]
                     if operation == "board" else observed["tickets"])
    assert observed == payload, {
        "before_order": [r["id"] for r in rows],
        "after_order": [r["id"] for r in observed_rows],
        "different_values": [r["id"] for r in observed_rows if r != by_id[r["id"]]],
    }
    assert native.snapshot() == after


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_native_detail_projects_due_deadline_before_and_after_physical_sweep(native, door):
    async def detail():
        if door == "rest":
            response = native.client.get(f"/projects/{native.schema}/tickets/1")
            assert response.status_code == 200, response.text
            return response.json()
        response = await native.manager.call_tool("ticket_read", {
            "action": "get", "ticket_id": 1, "project": native.schema,
        })
        blocks = response[0] if isinstance(response, tuple) else response
        return parse_tool_response(blocks[0].text)

    before = await detail()
    assert before["id"] == 1 and before.get("archived_at") == 1_209_601.0
    assert native.snapshot() == native.before
    with native.connection(native.schema, require_write=True) as conn:
        assert service.TicketService().archive_stale_tickets(conn, native.schema) == 2
    maintained = native.snapshot()
    after = await detail()
    assert after["id"] == 1 and after["archived_at"] == before["archived_at"]
    assert maintained["tickets"][0]["archived_at"] == before["archived_at"]
    assert native.snapshot() == maintained


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("query,expected", [("needles", {2, 3, 4, 6}), ("need", set())])
async def test_native_null_vector_search_keeps_word_semantics_before_and_after_backfill(
    native, door, query, expected
):
    async def search():
        if door == "rest":
            response = native.client.get(
                f"/projects/{native.schema}/tickets/search", params={"query": query}
            )
            assert response.status_code == 200, response.text
            return response.json()
        response = await native.manager.call_tool("ticket_search", {
            "project": native.schema, "query": query,
        })
        blocks = response[0] if isinstance(response, tuple) else response
        payload = parse_tool_response(blocks[0].text)
        assert not payload.get("error"), payload
        return payload

    before = await search()
    assert native.snapshot() == native.before
    assert {row["id"] for row in before.get("tickets", [])} == expected
    with native.connection(native.schema, require_write=True) as conn:
        assert service.TicketService()._backfill_null_tsvectors(conn, native.schema) == 1
    maintained = native.snapshot()
    assert await search() == before
    assert native.snapshot() == maintained


@pytest.mark.asyncio
async def test_native_null_and_indexed_twins_rank_identically(native, monkeypatch):
    # Insert the same document through the real trigger, leaving its twin NULL.
    with native.connection(native.schema, require_write=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "INSERT INTO {}.tickets(title,description,type,status,created_at,updated_at) "
                "SELECT title,description,type,status,created_at,updated_at FROM {}.tickets "
                "WHERE id=%s RETURNING id"
            ).format(sql.Identifier(native.schema), sql.Identifier(native.schema)),
            (2,),
        )
        indexed_id = cur.fetchone()["id"]
    before = native.snapshot()
    by_id = {row["id"]: row for row in before["tickets"]}
    assert by_id[2]["content_tsvector"] is None
    assert by_id[indexed_id]["content_tsvector"] is not None
    for field in ("title", "description", "type", "status", "created_at", "updated_at"):
        assert by_id[2][field] == by_id[indexed_id][field]

    ranks = {}

    class CapturingCursor(RealDictCursor):
        def fetchall(self):
            rows = super().fetchall()
            if self.description and "rank" in {column.name for column in self.description}:
                ranks.update({row["id"]: row["rank"] for row in rows})
            return rows

    # Observe ranks from the actual service SELECT, never a duplicate test query.
    monkeypatch.setitem(native.snapshot.__globals__, "RealDictCursor", CapturingCursor)
    for door in ("mcp", "rest"):
        ranks.clear()
        payload = await read(native, door, "search")
        assert {2, indexed_id} <= {row["id"] for row in payload["tickets"]}
        assert ranks[2] == ranks[indexed_id] > 0
        assert native.snapshot() == before
