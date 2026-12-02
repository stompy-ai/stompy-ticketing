"""Remove served help one decision at a time; require exact named pytest RED."""

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
TEST = "tests/test_3996_parameter_descriptions.py"
LEGACY = "tests/test_cluster_c_fixes.py::TestBug186ResolutionParamDescription::test_resolution_description_lists_terminals_per_type"
LEGACY_NAME = "tests.test_cluster_c_fixes.TestBug186ResolutionParamDescription::test_resolution_description_lists_terminals_per_type"
P = "tests.test_3996_parameter_descriptions::"
SITES = (
    ("ticket", "confirm"), ("ticket", "limit"), ("ticket", "ticket_id"),
    ("ticket", "status"), ("ticket_read", "ticket_id"), ("ticket_read", "limit"),
    ("ticket_link", "ticket_id"), ("ticket_board", "limit"),
    ("ticket_search", "project"), ("ticket_search", "regex"),
)
TOOLS = ("ticket", "ticket_read", "ticket_link", "ticket_board", "ticket_search")
CONTRACTS = {
    P + f"test_control_schema_signature_and_implementation_unchanged[{t}]" for t in TOOLS
}
CONTROLS = CONTRACTS | {LEGACY_NAME}
UNIVERSE = CONTROLS | {
    P + f"test_useful_parameter_help_is_served[{t}-{p}]" for t, p in SITES
} | {P + "test_no_annotated_note_is_a_bare_string",
     P + "test_parameter_notes_are_at_most_200_characters"}


def field_node(source, tool, parameter):
    function, = (n for n in ast.walk(ast.parse(source))
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == tool)
    argument, = (a for a in function.args.args if a.arg == parameter)
    field, = (n for n in ast.walk(argument.annotation)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
              and n.func.id == "Field")
    return field


def replace_node(source, node, replacement):
    # AST columns count UTF-8 bytes, not Python string characters.
    lines = source.encode().splitlines(keepends=True)
    start = sum(map(len, lines[:node.lineno - 1])) + node.col_offset
    end = sum(map(len, lines[:node.end_lineno - 1])) + node.end_col_offset
    data = source.encode()
    return (data[:start] + replacement.encode() + data[end:]).decode()


def change_field(source, tool, parameter, mode):
    field = field_node(source, tool, parameter)
    if mode == "constraint":
        text = ast.get_source_segment(source, field)
        return replace_node(source, field, text[:-1] + ", le=199)")
    note, = (kw.value for kw in field.keywords if kw.arg == "description")
    replacement = "None" if mode == "remove" else repr(note.value + "x" * 201)
    return replace_node(source, note, replacement)


def run(repo, directory, label, expected):
    xml = directory / (label + ".xml")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "pytest_asyncio.plugin", TEST, LEGACY,
         "-q", "-p", "no:cacheprovider", "--junitxml=" + str(xml)],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(repo),
                       "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=60,
    )
    assert xml.exists(), (label, result.stdout, result.stderr)
    rows = list(ET.parse(xml).iter("testcase"))  # our private pytest report
    names = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows
              if r.find("failure") is not None}
    assert result.returncode == (1 if expected else 0), (label, result.stdout, result.stderr)
    assert failed == expected, (label, sorted(failed), sorted(expected), result.stdout)
    assert names == UNIVERSE and len(rows) == len(names), (label, names ^ UNIVERSE)
    assert not [r for r in rows if r.find("error") is not None or r.find("skipped") is not None]
    assert CONTROLS - expected <= names - failed
    print(json.dumps({"cut": label, "pytest_exit": result.returncode,
                      "failed": sorted(failed), "green_controls": sorted(CONTROLS - expected),
                      "every_other_case_green": True}), flush=True)


def main():
    paths = ("stompy_ticketing/mcp_tools.py", "stompy_ticketing/read_tools.py")
    originals = {p: (ROOT / p).read_bytes() for p in paths}
    hashes = {p: hashlib.sha256(data).hexdigest() for p, data in originals.items()}
    with tempfile.TemporaryDirectory(prefix="red3996-") as temporary:
        directory = Path(temporary)
        repo = directory / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*",
        ))
        run(repo, directory, "green", set())
        for tool, parameter in SITES:
            path = paths[1 if tool == "ticket_read" else 0]
            target = repo / path
            try:
                # Only the help decision changes; imports, defaults, types and bodies stay intact.
                target.write_text(change_field(originals[path].decode(), tool, parameter, "remove"))
                run(repo, directory, f"remove_{tool}_{parameter}", {
                    P + f"test_useful_parameter_help_is_served[{tool}-{parameter}]",
                })
            finally:
                target.write_bytes(originals[path])
        # Canary cuts demonstrate the AST, size and no-behaviour-change oracles themselves.
        target = repo / paths[0]
        for label, mode, parameter, expected in (
            ("oversized_help", "oversized", "status", P + "test_parameter_notes_are_at_most_200_characters"),
            ("validation_changed", "constraint", "limit",
             P + "test_control_schema_signature_and_implementation_unchanged[ticket]"),
        ):
            try:
                target.write_text(change_field(originals[paths[0]].decode(), "ticket", parameter, mode))
                run(repo, directory, label, {expected})
            finally:
                target.write_bytes(originals[paths[0]])
        alias = repo / "stompy_ticketing/parameter_help_canary.py"
        try:
            alias.write_text('from typing import Annotated\nLostHelp = Annotated[str, "lost help"]\n')
            run(repo, directory, "new_bare_alias", {P + "test_no_annotated_note_is_a_bare_string"})
        finally:
            alias.unlink()
        run(repo, directory, "restored", set())
    assert all(hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == h for p, h in hashes.items())
    print("PASS: 10 help decisions + 3 oracle canaries, exact exit 1/name sets; unaffected cases GREEN")


if __name__ == "__main__":
    main()
