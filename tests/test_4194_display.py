"""STOMPY-4194. Exercise serialized REST data at the pre-stamp boundary."""

from unittest.mock import Mock

from stompy_ticketing.ticket_display import _display_prefix, decorate_rest_tickets
from tests.test_4179_audit import world  # noqa: F401


def test_serialized_detail_uses_addressed_prefix(world):
    response = world.client.get("/projects/demo/tickets/1")
    assert response.status_code == 200
    payload = response.json()
    token = _display_prefix.set("OTHER")
    try:
        assert decorate_rest_tickets(payload, "demo", lambda _: "demo") == {
            **response.json(),
            "display_id": "DEMO-1",
        }
    finally:
        _display_prefix.reset(token)


def test_nested_cards_share_one_lookup_and_keep_raw_fields():
    card = dict(id=1, title="first", status="done", created_at=123)
    nested = dict(card, id=2)
    edge = dict(id=3, peer_id=2)
    card.update(links=[nested, edge], metadata=dict(nested))
    lookup = Mock(return_value="TEAM")
    decorate_rest_tickets({"tickets": [card]}, "owner/team", lookup)
    assert card["display_id"] == "TEAM-1"
    assert nested["display_id"] == "TEAM-2"
    assert "display_id" not in edge and "display_id" not in card["metadata"]
    assert card["created_at"] == 123
    lookup.assert_called_once_with("owner/team")


def test_no_cards_or_no_prefix():
    lookup = Mock(return_value=None)
    decorate_rest_tickets({"tickets": []}, "empty", lookup)
    lookup.assert_not_called()
    card = dict(id=2, title="no prefix", status="done")
    decorate_rest_tickets(card, "unknown", lookup)
    assert "display_id" not in card
    lookup.assert_called_once_with("unknown")
