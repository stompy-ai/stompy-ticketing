"""STOMPY-4244: use the same scoped ticket reference on every REST path."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from stompy_ticketing import api_routes
from tests.test_api import _make_mock_conn, _make_ticket_row


@pytest.fixture
def door(monkeypatch):
    conn, cur = _make_mock_conn(fetchone_value=_make_ticket_row(id=2))
    cur.fetchall.return_value = []
    db = Mock(return_value=nullcontext(conn))
    scoped = Mock(
        side_effect=lambda prefix, project: {"DRM": "dream", "ELSE": "elsewhere"}.get(
            prefix
        )
    )
    for key in (
        "_get_db_for_project",
        "_resolve_schema",
        "_on_ticket_write",
        "_actor_func",
        "_history_access",
        "_resolve_scoped_prefix",
    ):
        monkeypatch.setattr(api_routes, key, getattr(api_routes, key))
    api_routes.configure_routes(db, resolve_scoped_prefix_func=scoped)
    app = FastAPI()
    app.include_router(api_routes.router)
    with TestClient(app) as client:
        yield client, scoped, db


ROOT = "/projects/dream/tickets/"


def test_rest_get_display_and_numeric_are_one_ticket(door):
    client, scoped, _ = door
    numeric = client.get(ROOT + "2")
    assert numeric.status_code == 200
    scoped.assert_not_called()
    for ref in ("DRM-2", "drm-2"):
        display = client.get(ROOT + ref)
        assert display.status_code == 200, display.text
        assert display.json() == numeric.json()
        assert display.json()["id"] == 2
        scoped.assert_called_with("DRM", "dream")


@pytest.mark.parametrize("ref", ["UNKNOWN-2", "ELSE-2"])
@pytest.mark.parametrize(
    "method,suffix,body",
    [
        ("GET", "", None),
        ("PUT", "", {"title": "Revision"}),
        ("POST", "/move", {"status": "done"}),
        ("GET", "/links", None),
        ("POST", "/links", {"target_id": 1}),
        ("DELETE", "/links/1", None),
        ("GET", "/history", None),
        ("DELETE", "?confirm=true", None),
    ],
)
def test_foreign_or_unknown_never_opens_project(door, ref, method, suffix, body):
    client, scoped, db = door
    result = client.request(method, ROOT + ref + suffix, json=body)
    assert result.status_code == 404, result.text
    assert "elsewhere" not in result.text
    scoped.assert_called_once_with(ref.split("-")[0], "dream")
    db.assert_not_called()


@pytest.mark.parametrize("ref", ["DRM-0", "DRM-1000000000", "bad-ref", "0"])
def test_invalid_path_never_opens_project(door, ref):
    client, _, db = door
    assert client.get(ROOT + ref).status_code == 422
    db.assert_not_called()
