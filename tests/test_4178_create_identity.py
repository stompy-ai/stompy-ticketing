"""Only the filer's own create receipt gains a numeric actor."""
import asyncio
import inspect
from unittest.mock import patch

import pytest
from toon import decode

from tests.test_4179_audit import world  # noqa: F401
from stompy_ticketing import mcp_tools
from tests import test_4179_audit as audit
from tests.test_ticket_authors_1594 import _register, _ticket


@pytest.fixture(autouse=True)
def personal(monkeypatch, request):
    register = mcp_tools.register_ticketing_tools

    def setup(*args, **kwargs):
        if "personal_actor_func" in inspect.signature(register).parameters:
            kwargs["personal_actor_func"] = lambda: getattr(request, "param", True)
        return register(*args, **kwargs)

    monkeypatch.setattr(mcp_tools, "register_ticketing_tools", setup)
    monkeypatch.setattr(audit, "register_ticketing_tools", setup)


def answer(actor, stored, action="create"):
    tool, service = _register(actor=lambda: actor, display=lambda ids: {stored: "A member"})
    for method in (service.create_ticket, service.update_ticket, service.get_ticket):
        method.return_value = _ticket(created_by=stored, description="short")
    with patch("stompy_ticketing.duplicates.find_possible_duplicates", return_value=[]):
        response = asyncio.run(tool(action=action, title=None if action == "get" else "t", ticket_id=7, project="proj"))
    return decode(response)


@pytest.mark.parametrize("actor", ["51", "5692"])
def test_create_matches_get(actor):
    ticket = answer(actor, actor)["ticket"]
    assert ticket["created_by_display"] == "A member"
    assert ticket["created_by"] == answer(actor, actor, "get")["created_by"] == actor


@pytest.mark.parametrize("actor,stored", [("51", "5692"), (None, "51"), ("auth0|abc", "auth0|abc")])
def test_unverified_creator_hidden(actor, stored):
    ticket = answer(actor, stored)["ticket"]
    assert ticket["id"] == 7 and "created_by" not in ticket


def test_update_card_stays_private():
    ticket = answer("5692", "51", "update")["ticket"]
    assert ticket["id"] == 7 and "created_by" not in ticket


async def test_real_receipts_follow_the_authenticated_filer(world):
    for actor in ("51", "5692"):
        world.actor = actor
        receipt = await world.call("mcp", "create", title=f"Own proof {actor}")
        ticket = receipt["ticket"]
        stored = world.query("SELECT created_by FROM tickets WHERE id=%s", (ticket["id"],))
        fetched = await world.call("mcp", "get", ticket["id"])
        assert ticket["created_by"] == fetched["created_by"] == stored[0]["created_by"] == actor


@pytest.mark.parametrize("personal", [False], indirect=True, ids=["project-key"])
def test_delegated_actor_hidden(personal):
    ticket = answer("51", "51")["ticket"]
    assert ticket["id"] == 7 and "created_by" not in ticket
