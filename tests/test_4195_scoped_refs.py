"""STOMPY-4195. No schema fallback across physical projects."""

from unittest.mock import Mock

import pytest

from stompy_ticketing.mcp_tools import register_ticketing_tools
from tests.test_prefixed_refs_tools import _make_mock_mcp, _run
from tests.tool_response import parse_tool_response


@pytest.mark.parametrize(
    "tool,args",
    [
        ("ticket", dict(action="get", ticket_id="TH0-1")),
        ("ticket", dict(action="batch_close", ticket_ids="TH0-1", confirm=True)),
        (
            "ticket_link",
            dict(action="add", ticket_id=2, target_id="TH0-1", link_type="related"),
        ),
    ],
)
def test_scoped_refusal_precedes_schema_fallback(tool, args):
    mcp = _make_mock_mcp()
    scoped = Mock(return_value=None)
    db = Mock()
    legacy = Mock(return_value="private_main")
    register_ticketing_tools(
        mcp,
        db,
        lambda p: None,
        lambda p: p,
        resolve_schema_func=lambda p: "private_main",
        resolve_prefix_func=legacy,
        resolve_scoped_prefix_func=scoped,
    )
    out = parse_tool_response(
        _run(mcp._registered_tools[tool](project="tenant", **args))
    )
    assert "Unknown ticket prefix" in out["message"]
    assert "private_main" not in str(out)
    scoped.assert_called_once_with("TH0", "tenant")
    legacy.assert_not_called()
    db.assert_not_called()
