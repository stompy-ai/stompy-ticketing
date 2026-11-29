"""Named behavioral reverts for session search and mutation-free move retries."""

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
FILES = ["tests/test_3939_ticket_retries.py", "tests/test_3939_ticket_retries_pg.py"]
U, N = ("tests.test_3939_ticket_retries::", "tests.test_3939_ticket_retries_pg::")
STATUS_CASES = (
    "task-backlog", "task-in_progress", "task-done", "task-cancelled", "task-parked",
    "bug-triage", "bug-confirmed", "bug-in_progress", "bug-resolved", "bug-wont_fix", "bug-parked",
    "feature-proposed", "feature-approved", "feature-in_progress", "feature-shipped", "feature-rejected", "feature-parked",
    "decision-open", "decision-decided", "decision-deferred", "decision-parked",
)
SAME = {U + "test_same_status_preserves_row_and_history_without_commit_or_maintenance[" + c + "]"
        for c in STATUS_CASES}
NATIVE = {N + "test_native_retry_reports_unchanged_and_preserves_all_stored_rows[" + case + "-" + door + "]"
          for case in ("1-parked", "2-parked", "3-parked", "4-parked", "5-resolved", "6-in_progress")
          for door in ("mcp", "rest")}
CLI = {N + "test_pinned_cli_retries_succeed_and_read_back_unchanged_state[" + c + "]"
       for c in ("1-parked", "5-resolved", "6-in_progress")}
TERMINAL = {U + "test_terminal_bug_retry_does_not_notify_and_reports_current_previous_status"}
REASON = {U + "test_park_retry_does_not_replace_existing_reason_or_revisit_date"}
SEARCH = {U + "test_search_uses_session_project_for_validation_and_acquisition",
          N + "test_native_search_resolves_session_once_and_reads_same_project"}
MCP = {n for n in NATIVE if n.endswith("-mcp]")}
REST = NATIVE - MCP
CONTROLS = {
    U + "test_control_search_without_session_refuses_before_database",
    U + "test_control_session_resolution_error_refuses_before_database",
    U + "test_control_entering_parked_still_requires_reason",
    U + "test_control_real_move_still_commits_and_maintains",
    U + "test_control_real_terminal_bug_move_still_notifies_and_reports_transition",
} | {N + "test_control_native_real_move_still_changes_status_and_records_history[" + d + "]"
     for d in ("mcp", "rest")}


def cuts():
    return [
        ("session_validation_uses_raw_argument", "stompy_ticketing/mcp_tools.py",
         "project_check = check_project_func(project_name)", "project_check = check_project_func(project)", SEARCH),
        ("session_acquisition_uses_raw_argument", "stompy_ticketing/mcp_tools.py",
         "with get_db_func(project_name, require_write=False)", "with get_db_func(project, require_write=False)", SEARCH),
        ("explicit_project_refusal_ignored", "stompy_ticketing/mcp_tools.py",
         "project_check = check_project_func(project_name)",
         "project_check = check_project_func(project_name) if project is None else None",
         {U + "test_control_explicit_project_is_never_replaced_by_session[" + p + "]"
          for p in ("missing", "unauthorized", "session_project")}),
        ("same_status_retry_refused", "stompy_ticketing/ticket_transition.py",
         'if current["status"] == target_status and target_status in get_all_statuses(current["type"]):',
         'if False and current["status"] == target_status and target_status in get_all_statuses(current["type"]):',
         SAME | TERMINAL | REASON | NATIVE | CLI),
        ("unknown_type_or_status_admitted", "stompy_ticketing/ticket_transition.py",
         'and target_status in get_all_statuses(current["type"]):', ':',
         {U + "test_control_invalid_transition_or_unknown_status_still_refuses[" + c + "]"
          for c in ("bug-mystery-mystery", "unknown-parked-parked")}),
        ("retry_ignores_park_argument_refusal", "stompy_ticketing/ticket_transition.py",
         'if target_status != PARKED or reason is not None or revisit_by is not None:',
         'if False and (target_status != PARKED or reason is not None or revisit_by is not None):',
         {U + "test_control_same_status_nonpark_arguments_still_refuse[arguments" + n + "]"
          for n in ("0", "1")}),
        ("retry_schedules_maintenance", "stompy_ticketing/write_maintenance.py",
         'if getattr(result, "unchanged", None) is not True:',
         'if getattr(result, "unchanged", None) is not True or True:', SAME | TERMINAL | REASON | NATIVE | CLI),
        ("retry_reports_transition_and_notifies", "stompy_ticketing/move_answer.py",
         'if getattr(result, "unchanged", None) is True:',
         'if False and getattr(result, "unchanged", None) is True:', TERMINAL | MCP),
        ("retry_reuses_previous_history_status", "stompy_ticketing/ticket_projection.py",
         'ticket.status if getattr(ticket, "unchanged", None) is True',
         'ticket.status if False and getattr(ticket, "unchanged", None) is True', TERMINAL | MCP),
        ("rest_retry_invalidates_write_cache", "stompy_ticketing/api_routes.py",
         'if getattr(result, "unchanged", None) is not True:\n        _invalidate_ticket_cache(name)',
         'if True:\n        _invalidate_ticket_cache(name)', REST | CLI),
        ("retry_message_claims_new_move", "stompy_ticketing/ticket_transition.py",
         'response.message = f"already {target_status}"',
         'response.message = f"moved to {target_status}"', SAME | TERMINAL | NATIVE),
    ]


def run(repo, directory, label, expected, universe=None):
    xml = directory / (label + ".xml")
    result = subprocess.run([
        sys.executable, "-m", "pytest", *FILES, "-q", "-p", "no:cacheprovider", "--junitxml=" + str(xml),
    ], cwd=repo, env={**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=90)
    (directory / (label + ".log")).write_text(result.stdout + result.stderr)
    assert xml.exists(), result.stdout + result.stderr
    rows = list(ET.parse(xml).iter("testcase"))  # nosec B314: own private pytest report
    names = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows if r.find("failure") is not None}
    assert result.returncode == (1 if expected else 0), (label, result.stdout, result.stderr)
    assert failed == expected, (label, sorted(failed), sorted(expected), result.stdout)
    assert not [r for r in rows if r.find("error") is not None or r.find("skipped") is not None]
    assert names and len(rows) == len(names) and CONTROLS <= names - failed
    assert universe is None or names == universe
    print(json.dumps({"cut": label, "pytest_exit": result.returncode, "failed": sorted(failed),
                      "green_controls": sorted(CONTROLS), "every_other_case_green": True}), flush=True)
    return names


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--proof-dir", type=Path)
    args = parser.parse_args()
    assert os.environ.get("STOMPY_TICKETING_TEST_PG_DSN") or os.environ.get("TEST_DATABASE_URL")
    original = {p: (ROOT / p).read_bytes() for _, p, *_ in cuts()}
    hashes = {p: hashlib.sha256(data).hexdigest() for p, data in original.items()}
    with tempfile.TemporaryDirectory(prefix="red3939-") as temporary:
        directory = args.proof_dir or Path(temporary)
        directory.mkdir(parents=True, exist_ok=True)
        repo = Path(temporary) / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*",
        ))
        universe = run(repo, directory, "green", set())
        for label, path, before, after, expected in cuts():
            source = original[path].decode()
            assert source.count(before) == 1, (label, "decision needle changed")
            changed = source.replace(before, after, 1)
            assert api(source) == api(changed), (label, "imports/signatures changed")
            try:
                (repo / path).write_text(changed)
                run(repo, directory, label, expected, universe)
            finally:
                (repo / path).write_bytes(original[path])
        run(repo, directory, "restored", set(), universe)
    assert all(hashlib.sha256((ROOT / p).read_bytes()).hexdigest() == sha for p, sha in hashes.items())
    print("PASS: every behavioral cut pytest EXACTLY1 at its named set; controls GREEN; original bytes unchanged")


if __name__ == "__main__":
    main()
