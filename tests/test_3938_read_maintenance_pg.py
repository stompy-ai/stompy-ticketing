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
    # Deterministic infrastructure identity, distinct across parametrized cases.
    schema = "astra_3938_" + hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:16]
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
        assert len(before["tickets"]) == 5 and before["ticket_history"] == []
        assert before["tickets"][1]["content_tsvector"] is None
        manager = FastMCP("3938-native-maintenance")
        register_ticketing_tools(
            manager, connection, lambda project: None, lambda project: project,
            resolve_schema_func=lambda project: project,
        )
        for name in ("_get_db_for_project", "_resolve_schema", "_on_ticket_write", "_actor_func"):
            monkeypatch.setattr(api_routes, name, getattr(api_routes, name))
        api_routes.configure_routes(connection, lambda project: project)
        app = FastAPI()
        app.include_router(api_routes.router)
        with TestClient(app) as client:
            yield SimpleNamespace(
                schema=schema, manager=manager, client=client, before=before,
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
    assert {row["id"] for row in rows} == {2, 3, 4}
    if operation == "board":
        assert payload["archived_count"] == 2 and payload["total"] == 3
    # Old reads ran these two operations before selecting. Run the same
    # physical maintenance explicitly, then compare the complete response.
    with native.connection(native.schema, require_write=True) as conn:
        assert service.TicketService().archive_stale_tickets(conn, native.schema) == 1
        assert service.TicketService()._backfill_null_tsvectors(conn, native.schema) == 1
    maintained = native.snapshot()
    assert maintained["tickets"][0]["archived_at"] == FIXED_TIME
    assert maintained["tickets"][1]["content_tsvector"] is not None
    assert len(maintained["ticket_history"]) == 1
    assert await read(native, door, operation) == payload
    assert native.snapshot() == maintained


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_native_successful_write_runs_physical_archive_and_backfill(native, door):
    if door == "mcp":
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
    assert after["tickets"][0]["archived_at"] == FIXED_TIME
    assert after["tickets"][0]["updated_at"] == native.before["tickets"][0]["updated_at"]
    assert after["tickets"][1]["content_tsvector"] is not None
    assert [(row["ticket_id"], row["changed_by"]) for row in after["ticket_history"]
            if row["field_name"] == "archived_at"] == [(1, "system:auto_archive")]
