"""Ticket -> context is an explicit typed link, never a fallback (STOMPY-4109)."""

from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from stompy_ticketing import api_routes
from stompy_ticketing.models import ContextLinkResponse, TicketLinkResponse
from tests.test_cluster_c_fixes import _register
from tests.tool_response import parse_tool_response


@pytest.fixture
def links(monkeypatch):
    return _links(monkeypatch)


@pytest.fixture
def authenticated_links(monkeypatch):
    return _links(monkeypatch, actor_func=lambda: "107")


def _links(monkeypatch, actor_func=None):
    svc = MagicMock()
    svc.add_context_link.side_effect = lambda conn, schema, tid, data, *, changed_by: ContextLinkResponse(
        id=7, ticket_id=tid, **data.model_dump(mode="json")
    )
    svc.add_link.side_effect = lambda conn, schema, tid, data, *, changed_by: TicketLinkResponse(
        id=8, source_id=tid, **data.model_dump(mode="json")
    )
    monkeypatch.setattr(api_routes, "_service", svc)
    monkeypatch.setattr(api_routes, "_get_db_for_project", lambda *a, **k: nullcontext(None))
    if actor_func:
        monkeypatch.setattr(api_routes, "_actor_func", actor_func)
    tools, _ = _register(mock_svc=svc, actor_func=actor_func)
    app = FastAPI()
    app.include_router(api_routes.router)

    async def add(door, **body):
        if door == "mcp":
            raw = await tools["ticket_link"](action="add", ticket_id=1, **body)
            return parse_tool_response(raw)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.post("/projects/p/tickets/1/links", json=body)
            return response.status_code, response.json()

    return svc, add


@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("version", [None, "v1.10"])
async def test_requires_keeps_the_pin(authenticated_links, door, version):
    svc, add = authenticated_links
    pin = {} if version is None else {"context_version": version}
    result = await add(door, context_label="rules", link_type="requires", **pin)
    data = svc.add_context_link.call_args.args[-1]
    assert data.link_type.value == "requires"
    assert data.context_version == (version or "latest")
    if door == "rest":
        assert result[0] == 201 and result[1]["kind"] == "context"
    row = result["context_link"] if door == "mcp" else result[1]
    assert row["context_label"] == "rules" and row["link_type"] == "requires"
    assert row["context_version"] == (version or "latest")


@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("kind", ["blocks", "parent", "duplicate", "invented"])
async def test_context_type_never_downgrades_to_related(links, door, kind):
    svc, add = links
    result = await add(door, context_label="rules", link_type=kind)
    svc.add_context_link.assert_not_called()
    svc.add_link.assert_not_called()
    if door == "mcp":
        assert kind in result["message"]
    else:
        assert result[0] == 422 and kind in str(result[1])


@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("bad", [
    {"target_id": 2, "context_label": "rules"},
    {"target_id": 2, "link_type": "requires"},
    {"target_id": 2, "link_type": "implements"},
    {"target_id": 2, "context_version": "v1"},
    {"context_label": "  "},
    {"context_label": "rules", "context_version": ""},
])
async def test_invalid_target_never_writes(links, door, bad):
    svc, add = links
    result = await add(door, **bad)
    svc.add_context_link.assert_not_called()
    svc.add_link.assert_not_called()
    if door == "mcp":
        assert result["message"]
    else:
        assert result[0] == 422


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_ticket_blocks_and_untyped_context_stay_distinct(authenticated_links, door):
    svc, add = authenticated_links
    await add(door, target_id=2, link_type="blocks")
    assert svc.add_link.call_args.args[-1].link_type.value == "blocks"
    await add(door, context_label="rules")
    assert svc.add_context_link.call_args.args[-1].link_type.value == "related"
