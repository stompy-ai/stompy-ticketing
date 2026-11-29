"""Behavioral reverts: exact pytest exit 1/name sets, unchanged API and controls."""

import argparse
import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from defusedxml import ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
HOST = "stompy_ticketing/mcp_tools.py"
SCOPE = "stompy_ticketing/list_scope.py"
VALIDATOR = "stompy_ticketing/search_scope.py"
ENTRIES = ("plugin-ticket", "tools-ticket", "plugin-ticket_read", "tools-ticket_read")


def names(module, function, *cases, entries=ENTRIES):
    return {
        f"tests.test_3874_list_{module}::{function}[{entry}{'-' + case if case else ''}]"
        for entry in entries
        for case in (cases or ("",))
    }


CONTROLS = {
    "tests.test_3874_list_legacy::test_control_legacy_singular_bytes_queries_and_session_are_unchanged"
    f"[{scenario}-{tool}-{entry}]"
    for scenario in ("omitted", "card", "full", "missing", "unavailable")
    for tool in ("ticket", "ticket_read")
    for entry in ("tools", "plugin")
} | {
    "tests.test_write_gate_contract::test_every_ticket_action_acquires_with_the_right_gate",
    "tests.test_write_gate_contract::test_every_ticket_link_action_acquires_with_the_right_gate",
}
RAW = names("scope", "test_explicit_scope_reaches_host_without_session_lookup", "projects", "wildcard")
FILTERS = names("scope", "test_filters_and_both_offsets_reach_host_unchanged")
SHAPE = names("scope", "test_group_identity_counts_empty_groups_and_refusals_survive")
DECLINE = names("scope", "test_declined_scope_never_falls_back_to_a_session", "projects", "wildcard")
HOSTLESS = names("legacy", "test_hostless_scope_refuses_without_session_fallback", "projects", "wildcard")
BAD = "test_bad_scope_refuses_before_callback_or_legacy"
RUNTIME = "test_runtime_boundary_rejects_invalid_inputs_even_without_sdk_validation"


def bad(*cases):
    return names("refusals", BAD, *cases)


def cuts():
    return [
        ("aggregate_dispatch_uses_legacy_session", SCOPE, "if not scoped:", "if True:", RAW),
        (
            "plugin_drops_optional_host",
            "stompy_ticketing/plugin.py",
            "list_tickets_func=list_tickets_func,",
            "list_tickets_func=None,",
            {n for n in RAW if "[plugin-" in n},
        ),
        (
            "read_facade_drops_explicit_projects",
            "stompy_ticketing/read_tools.py",
            '("projects", projects),',
            '("projects", None),',
            names(
                "scope",
                "test_explicit_scope_reaches_host_without_session_lookup",
                "projects",
                entries=("plugin-ticket_read", "tools-ticket_read"),
            ),
        ),
        (
            "read_facade_drops_per_project_budget",
            "stompy_ticketing/read_tools.py",
            '("per_project_limit", per_project_limit),',
            '("per_project_limit", None),',
            names(
                "scope",
                "test_filters_and_both_offsets_reach_host_unchanged",
                entries=("plugin-ticket_read", "tools-ticket_read"),
            ),
        ),
        (
            "hostless_aggregate_uses_session",
            SCOPE,
            'return mcp_error("LIST_FAILED", "This host does not support multi-project lists; no session fallback.")',
            "return None",
            HOSTLESS,
        ),
        (
            "declined_aggregate_uses_session",
            SCOPE,
            'return mcp_error("LIST_FAILED", "The host declined this list scope; no session fallback was used.")',
            "return None",
            DECLINE,
        ),
        (
            "raw_selector_replaced",
            SCOPE,
            "project=project, projects=projects,",
            'project="session_project", projects=projects,',
            RAW,
        ),
        (
            "explicit_projects_discarded",
            SCOPE,
            "project=project, projects=projects,",
            "project=project, projects=None,",
            names("scope", "test_explicit_scope_reaches_host_without_session_lookup", "projects"),
        ),
        (
            "archive_filter_discarded",
            SCOPE,
            "project_offset=project_offset, include_archived=filters.include_archived,",
            "project_offset=project_offset, include_archived=False,",
            FILTERS,
        ),
        (
            "ticket_offset_discarded",
            SCOPE,
            "limit=limit, offset=offset, per_project_limit=per_project_limit,",
            "limit=limit, offset=0, per_project_limit=per_project_limit,",
            FILTERS,
        ),
        (
            "project_page_discarded",
            SCOPE,
            "project_offset=project_offset, include_archived=filters.include_archived,",
            "project_offset=0, include_archived=filters.include_archived,",
            FILTERS,
        ),
        (
            "mixed_selectors_admitted",
            VALIDATOR,
            "if project is not None and projects is not None:",
            "if False and project is not None and projects is not None:",
            bad("mixed", "mixed-wildcard"),
        ),
        (
            "empty_selection_admitted",
            VALIDATOR,
            "not 1 <= len(projects) <= MAX_PROJECTS",
            "not 0 <= len(projects) <= MAX_PROJECTS",
            bad("empty"),
        ),
        (
            "project_cap_removed",
            VALIDATOR,
            "len(projects) <= MAX_PROJECTS",
            "len(projects) <= MAX_PROJECTS + 1",
            bad("project-cap"),
        ),
        ("blank_selection_admitted", VALIDATOR, "or not name.strip() or", "or False or", bad("blank")),
        (
            "wildcard_member_admitted",
            SCOPE,
            'if projects is not None and "*" in projects:',
            'if False and projects is not None and "*" in projects:',
            bad("wildcard-member"),
        ),
        (
            "zero_per_project_budget_admitted",
            VALIDATOR,
            "not 1 <= value <= MAX_RESULTS",
            "not 0 <= value <= MAX_RESULTS",
            bad("zero-per-project"),
        ),
        (
            "result_cap_removed",
            VALIDATOR,
            "value <= MAX_RESULTS:",
            "value <= MAX_RESULTS + 1:",
            bad("total-cap", "per-project-cap"),
        ),
        (
            "negative_project_page_admitted",
            VALIDATOR,
            "not 0 <= project_offset <= MAX_OFFSET",
            "not -1 <= project_offset <= MAX_OFFSET",
            bad("negative-page"),
        ),
        (
            "project_page_cap_removed",
            VALIDATOR,
            "project_offset <= MAX_OFFSET:",
            "project_offset <= MAX_OFFSET + 1:",
            bad("page-cap"),
        ),
        (
            "explicit_list_project_page_admitted",
            VALIDATOR,
            "if project_offset and (projects is not None",
            "if False and project_offset and (projects is not None",
            bad("explicit-page"),
        ),
        ("ticket_offset_cap_removed", SCOPE, "offset <= MAX_OFFSET:", "offset <= MAX_OFFSET + 1:", bad("offset-cap")),
        (
            "boolean_budgets_coerced",
            SCOPE,
            "return value if isinstance(value, bool) else handler(value)",
            "return handler(value)",
            names(
                "refusals",
                "test_boolean_budgets_are_not_coerced_into_integers",
                "limit",
                "offset",
                "per_project_limit",
                "project_offset",
            ),
        ),
        (
            "omitted_selection_acquires_aggregation",
            SCOPE,
            'if projects is None and project != "*":',
            'if False and projects is None and project != "*":',
            bad("unselected-budget", "unselected-page", "singular-budget"),
        ),
        (
            "non_list_scope_admitted",
            SCOPE,
            'if action != "list":',
            'if False and action != "list":',
            names(
                "refusals",
                "test_non_list_read_refuses_scope_before_ticket_ref_lookup",
                "projects-get",
                "projects-list_tags",
                "wildcard-get",
                "wildcard-list_tags",
            ),
        ),
        (
            "projection_admission_removed",
            SCOPE,
            'if fields not in (None, "card", "full"):',
            'if False and fields not in (None, "card", "full"):',
            names("refusals", RUNTIME, "projection"),
        ),
        (
            "group_prefix_overwritten",
            SCOPE,
            "return toon_encode(payload)",
            'payload["projects"][0]["tickets"][0]["display_id"] = "WRONG-7"\n    return toon_encode(payload)',
            SHAPE,
        ),
        (
            "empty_group_hidden",
            SCOPE,
            "return toon_encode(payload)",
            'payload["projects"] = payload["projects"][:2]\n    return toon_encode(payload)',
            SHAPE,
        ),
        (
            "refusals_hidden",
            SCOPE,
            "return toon_encode(payload)",
            'payload["skipped_projects"] = []\n    return toon_encode(payload)',
            SHAPE,
        ),
        (
            "match_count_replaced_by_returned_count",
            SCOPE,
            "return toon_encode(payload)",
            'payload["projects"][0]["match_total"] = payload["projects"][0]["total"]\n    return toon_encode(payload)',
            SHAPE,
        ),
    ]


def api(source):
    tree = ast.parse(source)
    return (
        [ast.dump(n.args) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))],
        [ast.dump(n) for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))],
    )


def node(name):
    module, test = name.split("::", 1)
    return module.replace(".", "/") + ".py::" + test


def run(repo, proof, label, selected, expected):
    report = proof / (label + ".xml")
    names_expected = selected | CONTROLS
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *sorted(node(n) for n in names_expected),
            "-q",
            "-p",
            "no:cacheprovider",
            "--junitxml=" + str(report),
        ],
        cwd=repo,
        env={
            **os.environ,
            "PYTHONPATH": str(repo),
            "PYTHONDONTWRITEBYTECODE": "1",
            "DATABASE_URL": "",
            "TEST_DATABASE_URL": "",
            "STOMPY_TICKETING_TEST_PG_DSN": "",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    (proof / (label + ".log")).write_text(result.stdout + result.stderr)
    assert report.exists(), (label, result.stdout, result.stderr)
    rows = list(ET.parse(report).iter("testcase"))
    observed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows if r.find("failure") is not None}
    assert result.returncode == (1 if expected else 0), (label, result.stdout, result.stderr)
    assert observed == names_expected and len(rows) == len(observed), (label, observed ^ names_expected)
    assert not any(r.find("error") is not None or r.find("skipped") is not None for r in rows), label
    assert failed == expected, (label, sorted(failed), sorted(expected), result.stdout)
    assert CONTROLS <= observed - failed
    summary = dict(
        cut=label,
        pytest_exit=result.returncode,
        failed=sorted(failed),
        green_controls=sorted(CONTROLS),
        every_other_selected_case_green=True,
    )
    (proof / (label + ".json")).write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--proof-dir", type=Path, required=True)
    args = parser.parse_args()
    proof = args.proof_dir.resolve()
    proof.mkdir(parents=True, exist_ok=True)
    decisions = cuts()
    original = {p: (ROOT / p).read_bytes() for _, p, *_ in decisions}
    hashes = {p: hashlib.sha256(data).hexdigest() for p, data in original.items()}
    universe = set().union(*(expected for *_, expected in decisions))
    with tempfile.TemporaryDirectory(prefix="red3874-") as temporary:
        repo = Path(temporary) / "repo"
        shutil.copytree(
            ROOT,
            repo,
            ignore=shutil.ignore_patterns(
                ".git", ".venv*", ".claude", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache"
            ),
        )
        run(repo, proof, "green", universe, set())
        for label, path, before, after, expected in decisions:
            source = original[path].decode()
            assert source.count(before) == 1, (label, "decision needle changed")
            changed = source.replace(before, after, 1)
            assert api(source) == api(changed), (label, "imports or signatures changed")
            try:
                (repo / path).write_text(changed)
                # Other valid scopes still run alongside a focused cut.
                selected = expected | (
                    RAW
                    if label
                    in (
                        "plugin_drops_optional_host",
                        "read_facade_drops_explicit_projects",
                        "explicit_projects_discarded",
                    )
                    else set()
                )
                run(repo, proof, label, selected, expected)
            finally:
                (repo / path).write_bytes(original[path])
        run(repo, proof, "restored", universe, set())
    assert all(hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == h for p, h in hashes.items())
    print(
        f"PASS: {len(decisions)} behavioral cuts, pytest EXACTLY1 at named sets; "
        "controls GREEN; original bytes unchanged"
    )


if __name__ == "__main__":
    main()
