"""Exact-name behavioral proof for the optional host search-scope bridge."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

from red_3938_read_annotations import api

ROOT = Path(__file__).resolve().parents[2]
U = "tests.test_3913_search_scope::"
FILES = ["tests/test_3913_search_scope.py", "tests/test_3939_ticket_retries.py",
         "tests/test_3938_read_annotations.py", "tests/test_write_gate_contract.py",
         "tests/test_3913_singular_wire.py"]
HOST = "stompy_ticketing/mcp_tools.py"
SCOPE = "stompy_ticketing/search_scope.py"


def names(function: str, *cases: str) -> set[str]:
    return {U + function + "[" + entry + ("-" + case if case else "") + "]"
            for entry in ("plugin", "tools") for case in (cases or ("",))}


RAW = names("test_raw_scope_reaches_shared_host_before_any_session_or_database",
            "omitted", "wildcard", "projects", "singular")
FILTER = names("test_all_filters_and_paging_reach_shared_host_unchanged")
PAGE = names("test_implicit_project_page_reaches_host_without_session_binding")
PARTIAL = names("test_partial_refusal_and_empty_groups_are_not_rewritten_or_discarded")
PREFIX = names("test_host_answer_never_inherits_an_unrelated_display_prefix")
BODY = names("test_search_body_remains_synchronous_inside_the_coroutine")
BAD = "test_bad_selector_refuses_before_callback_or_legacy_io"
BAD_NAMES = names(BAD, "mixed", "mixed-wildcard", "empty", "project-cap", "blank-member",
                  "blank-single", "whitespace-single", "explicit-offset", "zero-total", "total-cap",
                  "zero-per-project", "per-project-cap", "negative-offset", "offset-cap")
VALID = RAW | FILTER | PAGE | PARTIAL | PREFIX | BODY
S = "tests.test_3913_singular_wire::"
SINGULAR = {S + "test_explicit_host_decline_keeps_singular_wire_and_access_byte_identical[" + scenario + "-" + entry + "]"
            for scenario in ("card", "full", "regex", "missing", "unavailable") for entry in ("tools", "plugin")}
DECLINE = {S + "test_host_decline_cannot_narrow_an_aggregate_to_a_session[" + scope + "]"
           for scope in ("omitted", "wildcard", "projects")}
CONTROLS = {
    "tests.test_3939_ticket_retries::" + function for function in (
        "test_search_uses_session_project_for_validation_and_acquisition",
        "test_control_search_without_session_refuses_before_database",
        "test_control_session_resolution_error_refuses_before_database",
        "test_control_real_move_still_commits_and_maintains",
    )
} | {
    "tests.test_3939_ticket_retries::test_control_explicit_project_is_never_replaced_by_session[" + p + "]"
    for p in ("missing", "unauthorized", "session_project")
} | {
    "tests.test_write_gate_contract::test_every_ticket_action_acquires_with_the_right_gate",
    "tests.test_write_gate_contract::test_every_ticket_link_action_acquires_with_the_right_gate",
    "tests.test_3938_read_annotations::test_tools_list_declares_each_reviewed_policy[ticket_search-True]",
}


def cuts() -> list[tuple]:
    return [
        ("older_host_silently_uses_session_for_new_scope", HOST,
         "if needs_scope_host(project, projects, per_project_limit, project_offset):",
         "if False and needs_scope_host(project, projects, per_project_limit, project_offset):",
         {U + "test_older_host_refuses_unsupported_scope_before_using_a_session[" + case + "-" + entry + "]"
          for case in ("projects", "wildcard", "per-project-limit", "project-page")
          for entry in ("plugin", "tools")}),
        ("host_scope_replaced_by_legacy_session_selection", HOST,
         "if search_tickets_func is not None:", "if False and search_tickets_func is not None:", VALID | BAD_NAMES | SINGULAR | DECLINE),
        ("raw_project_replaced_by_session", SCOPE, "project=project, projects=projects,",
         'project="session_should_not_select_search", projects=projects,', RAW | FILTER),
        ("explicit_projects_dropped", SCOPE, "project=project, projects=projects,",
         "project=project, projects=None,", names("test_raw_scope_reaches_shared_host_before_any_session_or_database", "projects") | FILTER),
        ("archive_filter_ignored", SCOPE, "include_archived=include_archived, regex=regex,",
         "include_archived=False, regex=regex,", FILTER),
        ("project_page_ignored", SCOPE, "project_offset=project_offset,",
         "project_offset=0,", PAGE),
        ("mixed_selectors_admitted", SCOPE, "if project is not None and projects is not None:",
         "if False and project is not None and projects is not None:", names(BAD, "mixed", "mixed-wildcard")),
        ("empty_project_list_admitted", SCOPE, "not 1 <= len(projects) <= MAX_PROJECTS",
         "not 0 <= len(projects) <= MAX_PROJECTS", names(BAD, "empty")),
        ("project_list_cap_removed", SCOPE, "len(projects) <= MAX_PROJECTS",
         "len(projects) <= MAX_PROJECTS + 1", names(BAD, "project-cap")),
        ("blank_selector_admitted", SCOPE, "or not name.strip() or", "or False or",
         names(BAD, "blank-member", "blank-single", "whitespace-single")),
        ("zero_result_cap_admitted", SCOPE, "not 1 <= value <= MAX_RESULTS",
         "not 0 <= value <= MAX_RESULTS", names(BAD, "zero-total", "zero-per-project")),
        ("result_cap_removed", SCOPE, "value <= MAX_RESULTS:", "value <= MAX_RESULTS + 1:",
         names(BAD, "total-cap", "per-project-cap")),
        ("negative_project_offset_admitted", SCOPE, "not 0 <= project_offset <= MAX_OFFSET",
         "not -1 <= project_offset <= MAX_OFFSET", names(BAD, "negative-offset")),
        ("project_offset_cap_removed", SCOPE, "project_offset <= MAX_OFFSET:",
         "project_offset <= MAX_OFFSET + 1:", names(BAD, "offset-cap")),
        ("explicit_scope_offset_admitted", SCOPE, "if project_offset and (projects is not None",
         "if False and project_offset and (projects is not None", names(BAD, "explicit-offset")),
        ("partial_refusals_discarded", SCOPE, "return toon_encode(payload)",
         'if payload.get("partial"):\n        payload["skipped_projects"] = []\n    return toon_encode(payload)', PARTIAL),
        ("searched_empty_group_hidden", SCOPE, "return toon_encode(payload)",
         'payload["projects"] = [p for p in payload["projects"] if p["tickets"]]\n    return toon_encode(payload)', PARTIAL),
        ("group_prefixes_replaced_by_one_prefix", SCOPE, "return toon_encode(payload)",
         'for group in payload["projects"]:\n        for ticket in group["tickets"]:\n            ticket["display_id"] = f\'WRONG-{ticket["id"]}\'\n    return toon_encode(payload)', VALID),
        ("singular_decline_not_delegated", HOST, "if scoped_answer is not None:", "if True:", SINGULAR),
        ("aggregate_decline_uses_session", SCOPE,
         'if project not in (None, "*") and projects is None and not needs_scope_host(project, projects, per_project_limit, project_offset):',
         'if True:', DECLINE),
    ]


def run(repo: Path, proof: Path, label: str, expected: set[str], universe: set[str] | None = None) -> set[str]:
    xml = proof / (label + ".xml")
    env = {**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1",
           "TEST_DATABASE_URL": "", "STOMPY_TICKETING_TEST_PG_DSN": "", "DATABASE_URL": ""}
    result = subprocess.run([sys.executable, "-m", "pytest", *FILES, "-q", "-p", "no:cacheprovider",
                             "--junitxml=" + str(xml)], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    (proof / (label + ".log")).write_text(result.stdout + result.stderr)
    assert xml.exists(), result.stdout + result.stderr
    rows = list(ET.parse(xml).iter("testcase"))
    observed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows if r.find("failure") is not None}
    assert result.returncode == (1 if expected else 0), (label, result.stdout, result.stderr)
    assert failed == expected, (label, sorted(expected), sorted(failed), result.stdout)
    assert not [r for r in rows if r.find("error") is not None or r.find("skipped") is not None]
    assert observed and len(rows) == len(observed) and CONTROLS <= observed - failed
    assert universe is None or observed == universe
    print(json.dumps({"cut": label, "pytest_exit": result.returncode, "failed": sorted(failed),
                      "green_controls": sorted(CONTROLS), "every_other_case_green": True}), flush=True)
    return observed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--proof-dir", type=Path)
    args = parser.parse_args()
    original = {path: (ROOT / path).read_bytes() for _, path, *_ in cuts()}
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in original.items()}
    with tempfile.TemporaryDirectory(prefix="red3913-") as temporary:
        proof = args.proof_dir or Path(temporary)
        proof.mkdir(parents=True, exist_ok=True)
        repo = Path(temporary) / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*"))
        universe = run(repo, proof, "green", set())
        for label, path, before, after, expected in cuts():
            source = original[path].decode()
            assert source.count(before) == 1, (label, "decision needle changed")
            changed = source.replace(before, after, 1)
            assert api(source) == api(changed), (label, "imports/signatures changed")
            try:
                (repo / path).write_text(changed)
                run(repo, proof, label, expected, universe)
            finally:
                (repo / path).write_bytes(original[path])
        run(repo, proof, "restored", set(), universe)
    assert all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == sha for path, sha in hashes.items())
    print("PASS: every behavioral cut pytest EXACTLY1 at its named set; controls GREEN; original bytes unchanged")


if __name__ == "__main__":
    main()
