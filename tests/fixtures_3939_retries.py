"""Private deterministic ticket rows and an actual loopback CLI transport."""

import hashlib
import os
import subprocess
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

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
from stompy_ticketing.write_maintenance import maintain

FIXED_TIME = 1700000000.0
DSN = os.environ.get("STOMPY_TICKETING_TEST_PG_DSN") or os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def native(monkeypatch, request):
    if not DSN:
        pytest.skip("explicit disposable loopback PostgreSQL required")
    target = psycopg2.extensions.parse_dsn(DSN)
    assert target.get("host") in {"127.0.0.1", "localhost", "::1"}
    assert target.get("dbname") == "laddertest" or target.get("dbname", "").startswith("test_3939_")
    schema = f"astra_3939_{os.getpid()}_" + hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:16]
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: FIXED_TIME))
    maintenance, invalidated, notified = Mock(wraps=maintain), Mock(), Mock()
    monkeypatch.setattr("stompy_ticketing.write_maintenance.maintain", maintenance)

    @contextmanager
    def connection(project=None, *, require_write=False):
        assert project == "session_project"
        with closing(psycopg2.connect(DSN, cursor_factory=RealDictCursor)) as conn:
            yield conn
            conn.commit()

    def snapshot():
        with connection("session_project") as conn, conn.cursor() as cur:
            rows = {}
            for table in ("tickets", "ticket_history"):
                cur.execute(sql.SQL("SELECT row_to_json(t) AS row FROM {}.{} t ORDER BY id").format(
                    sql.Identifier(schema), sql.Identifier(table)))
                rows[table] = [row["row"] for row in cur.fetchall()]
            return rows

    created = False
    try:
        with closing(psycopg2.connect(DSN)) as conn, conn, conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            assert cur.fetchone()[0] == target["dbname"]
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            created = True
            cur.execute(sql.SQL("CREATE TABLE {}.sessions(id text PRIMARY KEY)").format(sql.Identifier(schema)))
            cur.execute(get_all_ticket_tables_sql(schema))
            cur.execute(sql.SQL("ALTER TABLE {}.tickets ADD created_by text").format(sql.Identifier(schema)))
            for kind, status in [(kind, "parked") for kind in ("task", "bug", "feature", "decision")] + [
                ("bug", "resolved"), ("task", "in_progress"), ("bug", "resolved"),
            ]:
                cur.execute(sql.SQL(
                    "INSERT INTO {}.tickets(title,type,status,created_at,updated_at,closed_at,metadata) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)"
                ).format(sql.Identifier(schema)), (
                    "needle retry " + kind + " " + status, kind, status, FIXED_TIME, FIXED_TIME,
                    1.0 if status == "resolved" else None,
                    '{"parked":{"reason":"original reason","revisit_by":"2027-01-01"}}',
                ))
            cur.execute(sql.SQL("UPDATE {}.tickets SET content_tsvector=NULL").format(sql.Identifier(schema)))
            cur.execute(sql.SQL(
                "INSERT INTO {}.ticket_history(ticket_id,field_name,old_value,new_value,changed_at) "
                "SELECT id,'status','triage',status,%s FROM {}.tickets"
            ).format(sql.Identifier(schema), sql.Identifier(schema)), (FIXED_TIME - 5,))
        before = snapshot()
        assert len(before["tickets"]) == 7 and len(before["ticket_history"]) == 7
        manager = FastMCP("3939-native")
        register_ticketing_tools(
            manager, connection,
            lambda project: None if project == "session_project" else '{"error":"INVALID_PROJECT"}',
            lambda project: "session_project" if project is None else project,
            resolve_schema_func=lambda project: schema, notify_resolution_func=notified,
        )
        for name in ("_get_db_for_project", "_resolve_schema", "_on_ticket_write", "_actor_func"):
            monkeypatch.setattr(api_routes, name, getattr(api_routes, name))
        api_routes.configure_routes(connection, lambda project: schema, invalidated, lambda: "101")
        app = FastAPI()
        app.include_router(api_routes.router)
        with TestClient(app) as client:
            yield SimpleNamespace(manager=manager, client=client, snapshot=snapshot, before=before,
                                  maintenance=maintenance, invalidated=invalidated, notified=notified)
    finally:
        if created:
            with closing(psycopg2.connect(DSN)) as conn, conn, conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
                cur.execute("SELECT COUNT(*) FROM pg_namespace WHERE nspname=%s", (schema,))
                assert cur.fetchone()[0] == 0


@contextmanager
def cli_transport(client, tmp_path):
    binary = os.environ.get("STOMPY_CLI_BIN")
    if not binary:
        pytest.skip("explicit pinned CLI binary required")

    class Bridge(BaseHTTPRequestHandler):
        def dispatch(self):
            assert self.headers.get("Authorization") == "Bearer synthetic-cli-key"
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            response = client.request(self.command, self.path, content=body,
                                      headers={"content-type": "application/json"})
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_POST = do_GET = dispatch

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()

    def invoke(*arguments):
        return subprocess.run([
            binary, "--api-url", f"http://127.0.0.1:{server.server_port}",
            "--api-key", "synthetic-cli-key", "--project", "session_project",
            "--output", "json", "ticket", *arguments,
        ], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=8)

    try:
        yield invoke
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        assert not worker.is_alive()
