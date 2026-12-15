"""Fail-closed action classifications, re-exported by the registration module."""

# STOMPY-1432: action classification driving the host's shared-project
# write-role gate (owner/contributor/admin refuses viewers).
# BOTH sets are declared, and acquisitions test membership of the READ set:
# an action in neither set acquires as WRITE, never silently as read.
# The existing contract pins disjointness and totality against tool Literals.
TICKET_WRITE_ACTIONS = frozenset(
    {"create", "update", "append", "move", "close", "archive", "batch_archive", "unarchive", "batch_move", "batch_close", "claim", "release", "claim_next", "delete"}
)
TICKET_READ_ACTIONS = frozenset({"get", "list", "list_tags", "history"})
TICKET_LINK_WRITE_ACTIONS = frozenset({"add", "remove"})
TICKET_LINK_READ_ACTIONS = frozenset({"list"})
