"""Agents must receive useful parameter notes; documentation cannot change calls."""

import ast
import json
from pathlib import Path

import pytest

from tests.schema_contract_3996 import capture

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = [
    ("ticket", "confirm", ("batch", "preview", "replace")),
    ("ticket", "limit", ("20", "200", "100")),
    ("ticket", "ticket_id", ("numeric", "prefix", "url")),
    ("ticket", "status", ("move", "list")),
    ("ticket_read", "ticket_id", ("numeric", "prefix", "url")),
    ("ticket_read", "limit", ("20", "200", "100")),
    ("ticket_link", "ticket_id", ("numeric", "prefix")),
    ("ticket_board", "limit", ("10", "0", "all")),
    ("ticket_search", "project", ("omit", "*", "every")),
    ("ticket_search", "regex", ("re2", "result", "title", "description")),
]


@pytest.fixture(scope="module")
def served():
    return capture()


@pytest.mark.parametrize("tool,parameter,meaning", REQUIRED, ids=[f"{t}-{p}" for t,p,_ in REQUIRED])
def test_useful_parameter_help_is_served(served, tool, parameter, meaning):
    note = served["tools"][tool]["inputSchema"]["properties"][parameter].get("description")
    assert note, f"{tool}.{parameter} has no served description"
    assert all(word in note.lower() for word in meaning), note


def test_no_annotated_note_is_a_bare_string():
    dead = []
    for path in sorted((ROOT / "stompy_ticketing").glob("*.py")):
        for annotation in ast.walk(ast.parse(path.read_text())):
            if isinstance(annotation, ast.Subscript) and ast.unparse(annotation.value).endswith("Annotated"):
                for note in annotation.slice.elts[1:]:
                    if isinstance(note, ast.Constant) and isinstance(note.value, str):
                        dead.append(f"{path.name}:{annotation.lineno}")
    assert not dead, f"Unserved bare-string notes: {dead}"


def test_parameter_notes_are_at_most_200_characters(served):
    oversized = {
        f"{tool}.{name}": len(prop["description"])
        for tool, spec in served["tools"].items()
        for name, prop in spec["inputSchema"]["properties"].items()
        if "description" in prop and len(prop["description"]) > 200
    }
    assert not oversized, oversized


@pytest.mark.parametrize("tool", ["ticket", "ticket_read", "ticket_link", "ticket_board", "ticket_search"])
def test_control_schema_signature_and_implementation_unchanged(served, tool):
    expected = json.loads((ROOT / "tests/fixtures/3996_parameter_contract.json").read_text())
    assert set(served["tools"]) == set(expected)
    assert served["hashes"][tool] == expected[tool]
    # Stripping schema help must never hide the actual description argument.
    if tool == "ticket":
        from tests.schema_contract_3996 import without_descriptions
        assert "description" in without_descriptions(served["tools"][tool])["inputSchema"]["properties"]
