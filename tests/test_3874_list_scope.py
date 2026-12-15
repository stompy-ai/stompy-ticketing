"""Aggregate list dispatch precedes session binding, coercion and tenant I/O."""

import pytest

from stompy_ticketing.mcp_tools import _bind_display, _unbind_display
from tests.fixtures_3874_list_scope import invoke, no_legacy, registered as _registered

registered = _registered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selector", [{"projects": ["alpha", "@two/alpha"]}, {"project": "*"}], ids=["projects", "wildcard"]
)
async def test_explicit_scope_reaches_host_without_session_lookup(registered, selector):
    assert await invoke(registered, **selector) == registered.payload
    registered.callback.assert_called_once_with(
        project=selector.get("project"),
        projects=selector.get("projects"),
        type_filter=None,
        status_filter=None,
        priority_filter=None,
        assignee=None,
        tags=None,
        grep=None,
        limit=20,
        offset=0,
        per_project_limit=20,
        project_offset=0,
        include_archived=False,
        fields="card",
    )
    no_legacy(registered)


@pytest.mark.asyncio
async def test_filters_and_both_offsets_reach_host_unchanged(registered):
    assert (
        await invoke(
            registered,
            project="*",
            type="bug",
            status="parked",
            priority="high",
            assignee="Astra",
            tags=["beta", "agent"],
            grep="auth*",
            limit=6,
            offset=3,
            per_project_limit=4,
            project_offset=20,
            include_archived=True,
            fields="full",
        )
        == registered.payload
    )
    registered.callback.assert_called_once_with(
        project="*",
        projects=None,
        type_filter="bug",
        status_filter="parked",
        priority_filter="high",
        assignee="Astra",
        tags="beta,agent",
        grep="auth*",
        limit=6,
        offset=3,
        per_project_limit=4,
        project_offset=20,
        include_archived=True,
        fields="full",
    )
    no_legacy(registered)


@pytest.mark.asyncio
async def test_group_identity_counts_empty_groups_and_refusals_survive(registered):
    token = _bind_display("unrelated", "WRONG")
    try:
        result = await invoke(registered, projects=["alpha", "@two/alpha", "empty", "private"])
    finally:
        _unbind_display(token)
    assert result == registered.payload
    no_legacy(registered)


@pytest.mark.asyncio
async def test_all_refused_is_an_explicit_partial_envelope(registered):
    registered.payload.update(projects=[], total=0, has_more_projects=False, next_project_offset=None)
    assert await invoke(registered, projects=["private"]) == registered.payload
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [{"projects": ["alpha"]}, {"project": "*"}], ids=["projects", "wildcard"])
async def test_declined_scope_never_falls_back_to_a_session(registered, selector):
    registered.callback.side_effect = None
    registered.callback.return_value = None
    result = await invoke(registered, **selector)
    assert result["error"] == "LIST_FAILED" and "declined" in result["message"]
    registered.callback.assert_called_once()
    no_legacy(registered)


@pytest.mark.asyncio
async def test_registered_schema_explains_explicit_scope_and_keeps_annotations(registered):
    tool = next(t for t in await registered.manager.list_tools() if t.name == registered.tool)
    assert {"projects", "per_project_limit", "project_offset"} <= tool.inputSchema["properties"].keys()
    assert "explicit" in tool.description.lower() and "skipped" in tool.description.lower()
    assert tool.annotations.readOnlyHint is (registered.tool == "ticket_read")
    assert tool.annotations.destructiveHint is (registered.tool == "ticket")
