"""Exact named decision reverts; unchanged legacy read/write controls stay green."""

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
TEST = "tests/test_3938_read_annotations.py"
# Approved factory-signature edits: every original case is a GREEN control.
FOREIGN_CONTROLS = (
    'tests/test_2145_update_that_updates_nothing.py',
    'tests/test_3912_renamed_ref_project.py',
    'tests/test_bounded_board_3284.py',
    'tests/test_card_links_3284.py',
    'tests/test_cluster_c_fixes.py',
    'tests/test_db_error_answers_3089.py',
    'tests/test_mcp_tools.py',
    'tests/test_not_found_envelope_1879.py',
    'tests/test_parked_1746.py',
    'tests/test_prefixed_refs_tools.py',
    'tests/test_ticket_payloads_1923_1895_1908.py',
    'tests/test_update_would_replace_2394.py',
)
P = "tests.test_3938_read_annotations::"
CONTROLS = {P + "test_control_legacy_" + name for name in (
    "reader_still_uses_its_read_connection", "mutator_still_requests_write_admission",
)}
POLICY = P + "test_host_supplied_annotation_objects_are_used_without_copying"
READ_META = {P + "test_tools_list_declares_each_reviewed_policy[" + name + "-True]"
             for name in ("ticket_board", "ticket_search", "ticket_read")}
WRITE_META = {P + "test_tools_list_declares_each_reviewed_policy[" + name + "-False]"
              for name in ("ticket", "ticket_link")}
WRITES = ("append", "archive", "batch_archive", "batch_close", "batch_move", "claim",
          "claim_next", "close", "create", "move", "release", "unarchive", "update")


def api(source: str) -> tuple:
    tree = ast.parse(source)
    return (
        [ast.dump(n.args) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))],
        [ast.dump(n) for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))],
    )


def run(repo: Path, directory: Path, label: str, expected: set[str], universe=None) -> set[str]:
    xml = directory / (label + ".xml")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", TEST, *FOREIGN_CONTROLS, "-v", "-p", "no:cacheprovider", "--junitxml=" + str(xml)],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=60,
    )
    assert xml.exists(), result.stdout + result.stderr
    # This is pytest's own report in our newly created private directory.
    rows = list(ET.parse(xml).iter("testcase"))  # nosec B314
    names = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows if r.find("failure") is not None}
    assert result.returncode == (1 if expected else 0), (label, result.stdout, result.stderr)
    assert failed == expected, (label, sorted(failed), sorted(expected), result.stdout)
    assert not [r for r in rows if r.find("error") is not None or r.find("skipped") is not None]
    assert len(rows) == len(names) and names and CONTROLS <= names - failed
    assert universe is None or names == universe, (label, names ^ universe)
    print(json.dumps({"cut": label, "pytest_exit": result.returncode, "failed": sorted(failed),
                      "green_controls": sorted(CONTROLS), "every_other_case_green": True}), flush=True)
    return names


def main() -> None:
    annotations = "stompy_ticketing/tool_annotations.py"
    tools = "stompy_ticketing/mcp_tools.py"
    reader = "stompy_ticketing/read_tools.py"
    cuts = [
        ("readonly_claims_write", annotations,
         'READ_ONLY = {"readOnlyHint": True, "destructiveHint": False}',
         'READ_ONLY = {"readOnlyHint": False, "destructiveHint": False}', READ_META),
        ("reversible_write_claims_destructive", annotations,
         'WRITE = {"readOnlyHint": False, "destructiveHint": False}',
         'WRITE = {"readOnlyHint": False, "destructiveHint": True}', WRITE_META),
        ("host_read_policy_ignored", tools,
         "_DEFAULT_READ_ONLY if read_only_annotations is None else read_only_annotations",
         "_DEFAULT_READ_ONLY if read_only_annotations is None else _DEFAULT_READ_ONLY", {POLICY}),
        ("host_write_policy_ignored", tools,
         "_DEFAULT_WRITE if write_annotations is None else write_annotations",
         "_DEFAULT_WRITE if write_annotations is None else _DEFAULT_WRITE", {POLICY}),
        ("read_facade_admits_mutators", reader,
         'if action not in ("get", "list", "list_tags"):',
         'if False and action not in ("get", "list", "list_tags"):',
         {P + "test_read_facade_refuses_every_mutator_before_project_or_database[" + a + "]" for a in WRITES}),
        ("read_projection_discarded", reader, "fields=fields,", "fields=None,",
         {P + "test_new_reader_uses_the_same_read_handlers_and_shape[" + a + "]"
          for a in ("get-card", "list-full")}),
        ("new_read_tool_unannotated", reader, "annotations=READ_ONLY)", "annotations=None)",
         {P + "test_tools_list_declares_each_reviewed_policy[ticket_read-True]", POLICY}),
    ]
    originals = {path: (ROOT / path).read_bytes() for _, path, *_ in cuts}
    fingerprints = {p: hashlib.sha256(data).hexdigest() for p, data in originals.items()}
    with tempfile.TemporaryDirectory(prefix="red3938-") as temporary:
        directory = Path(temporary)
        repo = directory / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*",
        ))
        universe = run(repo, directory, "green", set())
        for label, path, before, after, failures in cuts:
            source = originals[path].decode()
            assert source.count(before) == 1, label
            changed = source.replace(before, after, 1)
            assert api(source) == api(changed), (label, "imports/signatures changed")
            target = repo / path
            try:
                target.write_text(changed)
                run(repo, directory, label, failures, universe)
            finally:
                target.write_bytes(originals[path])
        run(repo, directory, "restored", set(), universe)
    assert all(hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == h for p, h in fingerprints.items())
    print("PASS: seven exact named pytest-exit1 decisions; all unaffected cases GREEN; original worktree untouched")


if __name__ == "__main__":
    main()
