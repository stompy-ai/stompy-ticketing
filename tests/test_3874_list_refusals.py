"""Invalid scope and non-list aggregation refuse before lookup or mutation."""

import pytest

from tests.fixtures_3874_list_scope import invoke, no_legacy, registered as _registered

BAD = [
    ("mixed", {"project": "alpha", "projects": ["beta"]}),
    ("mixed-wildcard", {"project": "*", "projects": ["alpha"]}),
    ("empty", {"projects": []}),
    ("project-cap", {"projects": ["p"] * 21}),
    ("blank", {"projects": [" "]}),
    ("nul", {"projects": ["p\x00x"]}),
    ("long", {"projects": ["p" * 1025]}),
    ("wildcard-member", {"projects": ["*"]}),
    ("zero-total", {"projects": ["p"], "limit": 0}),
    ("total-cap", {"projects": ["p"], "limit": 101}),
    ("zero-per-project", {"projects": ["p"], "per_project_limit": 0}),
    ("per-project-cap", {"projects": ["p"], "per_project_limit": 101}),
    ("negative-page", {"project": "*", "project_offset": -1}),
    ("page-cap", {"project": "*", "project_offset": 2147483648}),
    ("explicit-page", {"projects": ["p"], "project_offset": 20}),
    ("negative-offset", {"projects": ["p"], "offset": -1}),
    ("offset-cap", {"projects": ["p"], "offset": 2147483648}),
    ("unselected-budget", {"per_project_limit": 3}),
    ("unselected-page", {"project_offset": 20}),
    ("singular-budget", {"project": "p", "per_project_limit": 3}),
    ("singular-page", {"project": "p", "project_offset": 20}),
    ("grep-cap", {"projects": ["p"], "grep": "x" * 201}),
]

registered = _registered


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [v for _, v in BAD], ids=[k for k, _ in BAD])
async def test_bad_scope_refuses_before_callback_or_legacy(registered, arguments):
    result = await invoke(registered, **arguments)
    assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["get", "list_tags"])
@pytest.mark.parametrize(
    "scope",
    [{"projects": ["p"]}, {"project": "*"}, {"per_project_limit": 3}, {"project_offset": 20}],
    ids=["projects", "wildcard", "budget", "page"],
)
async def test_non_list_read_refuses_scope_before_ticket_ref_lookup(registered, action, scope):
    result = await invoke(registered, action=action, ticket_id="PREFIX-1", **scope)
    assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "create",
        "update",
        "append",
        "move",
        "close",
        "archive",
        "batch_archive",
        "unarchive",
        "batch_move",
        "batch_close",
        "claim",
        "release",
        "claim_next",
    ],
)
async def test_mutation_cannot_accept_aggregate_scope(registered, action):
    # ticket_read rejects writes at its earlier, existing runtime boundary.
    if registered.tool == "ticket_read":
        fn = registered.manager._tool_manager.get_tool(registered.tool).fn
        from tests.tool_response import parse_tool_response

        result = parse_tool_response(await fn(action=action, projects=["p"]))
        assert result["error"] == "READ_ONLY_ACTION"
    else:
        result = await invoke(registered, action=action, project="*", ticket_id="PREFIX-1")
        assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["limit", "offset", "per_project_limit", "project_offset"])
async def test_boolean_budgets_are_not_coerced_into_integers(registered, field):
    result = await invoke(registered, project="*", **{field: True})
    assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy(registered)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"projects": "alpha"},
        {"projects": [False]},
        {"projects": [1]},
        {"projects": [None]},
        {"project": False, "projects": ["alpha"]},
        {"projects": ["alpha"], "fields": "unknown"},
        {"projects": ["alpha"], "type": "unknown"},
        {"projects": ["alpha"], "priority": "unknown"},
    ],
    ids=[
        "list-type",
        "boolean-member",
        "integer-member",
        "null-member",
        "boolean-project",
        "projection",
        "type",
        "priority",
    ],
)
async def test_runtime_boundary_rejects_invalid_inputs_even_without_sdk_validation(registered, arguments):
    from tests.tool_response import parse_tool_response

    fn = registered.manager._tool_manager.get_tool(registered.tool).fn
    result = parse_tool_response(await fn(action="list", **arguments))
    assert result["error"] == "INVALID_ARGUMENT"
    registered.callback.assert_not_called()
    no_legacy(registered)
