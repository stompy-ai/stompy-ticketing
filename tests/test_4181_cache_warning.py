"""A failed refresh never changes the durable write or leaks its error text."""
import logging
from unittest.mock import Mock

import pytest

from stompy_ticketing import api_routes, mcp_tools, ticket_audit
from tests import test_4179_audit as audit
from tests.test_4179_audit import world  # noqa: F401
from tests.test_ticket_authors_1594 import _db, _mcp
from tests.tool_response import parse_tool_response


def warnings(caplog):
    return [r for r in caplog.records if r.getMessage().partition(" ")[0] == "ticket_cache_invalidation_failed"]


def check_warning(caplog, door):
    record, = warnings(caplog)
    assert record.levelno == logging.WARNING
    assert (record.project, record.door, record.error_type) == ("demo", door, "RuntimeError")
    for field in ("project=demo", f"door={door}", "error_type=RuntimeError"):
        assert field in record.getMessage()
    assert "private detail" not in caplog.text


@pytest.mark.parametrize("door", ["rest", "mcp"])
@pytest.mark.parametrize("fails", [True, False])
async def test_refresh_after_delete(door, fails, monkeypatch, caplog):
    hook = Mock(side_effect=RuntimeError("private detail") if fails else None)
    deleted = {"action": "deleted"}
    for module in (ticket_audit, mcp_tools):
        monkeypatch.setattr(module, "delete_ticket", Mock(return_value=deleted.copy()))
    if door == "rest":
        monkeypatch.setattr(api_routes, "_get_db_for_project", _db)
        monkeypatch.setattr(api_routes, "_resolve_schema", None)
        monkeypatch.setattr(api_routes, "_on_ticket_write", hook)
        result = api_routes.delete_project_ticket("demo", 1, confirm=True)
    else:
        manager, tools = _mcp()
        mcp_tools.register_ticketing_tools(
            manager, _db, lambda project: None, lambda project: project, cache_invalidator_func=hook,
        )
        result = parse_tool_response(await tools["ticket"](
            action="delete", ticket_id=1, project="demo", confirm=True,
        ))
    assert result == deleted
    hook.assert_called_once_with("demo")
    if fails:
        check_warning(caplog, door)
    else:
        assert not warnings(caplog)


@pytest.fixture
def refresh(monkeypatch):
    register = audit.register_ticketing_tools
    hook = Mock(side_effect=RuntimeError("private detail"))

    def setup(*args, **kwargs):
        return register(*args, cache_invalidator_func=hook, **kwargs)

    monkeypatch.setattr(audit, "register_ticketing_tools", setup)
    return hook


@pytest.mark.parametrize("door", ["rest", "mcp"])
async def test_committed_delete_survives_refresh_failure(refresh, world, door, caplog):
    world.invalidated.side_effect = RuntimeError("private detail")
    hook = refresh if door == "mcp" else world.invalidated
    assert (await world.call(door, "delete"))["action"] == "preview"
    hook.assert_not_called()
    assert not warnings(caplog)
    assert (await world.call(door, "delete", confirm=True))["action"] == "deleted"
    hook.assert_called_once_with("demo")
    assert not world.query("SELECT id FROM tickets WHERE id=1")
    assert len(world.query("SELECT ticket_id FROM ticket_deletions WHERE ticket_id=1")) == 1
    check_warning(caplog, door)
