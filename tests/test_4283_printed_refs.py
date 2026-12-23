"""Printed addresses must survive a round trip without dropping the owner."""

from unittest.mock import Mock

import pytest

from stompy_ticketing.refs import TicketRefError, coerce_ticket_ref


@pytest.mark.parametrize("host", ["www.stompy.ai", "staging.stompy.ai", "stompy.ai"])
def test_canonical_owner_preserved(host):
    ref = f"https://{host}/@alice/my%20project/t/ABC-7"
    resolve = Mock(return_value="alice/my project")
    assert coerce_ticket_ref(ref, None, scoped=resolve) == ("alice/my project", 7)
    resolve.assert_called_once_with("ABC", "alice/my project")


def test_dashboard_home_and_canonical_numeric():
    for path in ("dashboard/projects/demo/tickets/7?home=alice", "@alice/demo/t/7"):
        assert coerce_ticket_ref("https://www.stompy.ai/" + path, None) == ("alice/demo", 7)


@pytest.mark.parametrize(
    "path",
    [
        "www.stompy.ai.evil.invalid/@alice/demo/t/1",
        "www.stompy.ai@evil.invalid/@alice/demo/t/1",
        "www.stompy.ai/@alice/demo%2Fother/t/1",
        "www.stompy.ai/@alice/demo/c/1",
        "www.stompy.ai/@alice/demo/t/1/more",
        "www.stompy.ai/dashboard/projects/demo/tickets/2?home=bad%2Fname",
        "www.stompy.ai/@alice/demo/t/ABC-0",
    ],
)
def test_bad_addresses_refused(path):
    with pytest.raises(TicketRefError):
        coerce_ticket_ref("https://" + path, None, scoped=lambda p, a: a)


def test_explicit_mismatch_names_both_before_prefix_lookup():
    from stompy_ticketing.refs import TicketProjectMismatch

    scoped = Mock()
    link = "https://stompy.ai/@alice/demo/t/DEMO-2"
    with pytest.raises(TicketProjectMismatch, match="alice/demo.*bob/demo"):
        coerce_ticket_ref(link, "bob/demo", scoped=scoped)
    scoped.assert_not_called()


def test_prefix_cannot_override_the_link():
    link = "https://stompy.ai/@alice/demo/t/OTHER-2"
    with pytest.raises(TicketRefError, match="Unknown ticket prefix"):
        coerce_ticket_ref(link, None, lambda prefix: "bob/demo")


def test_ticket_link_resolves_target_in_source_url_project():
    from stompy_ticketing.mcp_tools import register_ticketing_tools
    from tests.test_prefixed_refs_tools import _make_mock_mcp, _run
    from tests.tool_response import parse_tool_response

    mcp = _make_mock_mcp()
    scoped = Mock(return_value=None)
    db = Mock()
    register_ticketing_tools(
        mcp, db, lambda p: None, lambda p: p, resolve_scoped_prefix_func=scoped
    )
    result = parse_tool_response(
        _run(mcp._registered_tools["ticket_link"](
            action="add", ticket_id="https://www.stompy.ai/@alice/demo/t/1",
            target_id="OTHER-2", link_type="related",
        ))
    )
    scoped.assert_called_once_with("OTHER", "alice/demo")
    assert "Unknown ticket prefix" in result["message"]
    db.assert_not_called()
