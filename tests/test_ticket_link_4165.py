"""STOMPY-4165: references belongs only to context targets."""

import pytest
from mcp.server.fastmcp import FastMCP

from tests.test_4109_context_requirements import authenticated_links, links  # noqa: F401
from tests.test_cluster_c_fixes import _register

TICKET_TYPES = {"blocks", "parent", "related", "duplicate"}


@pytest.mark.parametrize("door", ["mcp", "rest"])
async def test_references_refused_for_ticket_by_name(links, door):
    service, add = links
    result = await add(door, target_id=2, link_type="references")
    service.add_link.assert_not_called()
    service.add_context_link.assert_not_called()
    if door == "mcp":
        assert result["error"] == "INVALID_LINK_TYPE"
        message = result["message"]
    else:
        status, body = result
        assert status == 422
        [error] = [e for e in body["detail"] if e["type"] == "INVALID_LINK_TYPE"]
        assert error["loc"][-1] == "link_type"
        message = error["msg"]
    for token in {"references", *TICKET_TYPES}:
        assert token in message


def test_link_type_schema_separates_targets():
    tools, _ = _register()
    sdk = FastMCP("link-contract")
    sdk.add_tool(tools["ticket_link"])
    schema = sdk._tool_manager.get_tool("ticket_link").parameters
    options = schema["properties"]["link_type"]["anyOf"]
    choices = {o.get("description"): set(o["enum"]) for o in options if "enum" in o}
    assert choices.get("target_id") == TICKET_TYPES
    assert "references" in choices["context_label"]


@pytest.mark.parametrize("door", ["mcp", "rest"])
@pytest.mark.parametrize("kind", [*sorted(TICKET_TYPES), "references"])
async def test_receipt_echoes_link_type(authenticated_links, door, kind):
    service, add = authenticated_links
    context = kind == "references"
    target = {"context_label": "rules"} if context else {"target_id": 2}
    result = await add(door, link_type=kind, **target)
    if door == "rest":
        assert result[0] == 201
        row = result[1]
    else:
        row = result["context_link" if context else "link"]
    writer = service.add_context_link if context else service.add_link
    assert row["link_type"] == writer.call_args.args[-1].link_type.value == kind
