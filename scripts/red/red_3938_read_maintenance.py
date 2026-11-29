"""Named decision reverts for write-free ticket reads, using disposable PG."""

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
U = "tests.test_3938_read_maintenance::"
N = "tests.test_3938_read_maintenance_pg::"
META = "tests.test_3938_read_annotations::"
TARGETS = [
    "tests/test_3938_read_maintenance.py",
    "tests/test_3938_read_maintenance_pg.py",
    "tests/test_3938_read_annotations.py",
]
CONTROLS = {META + "test_control_legacy_" + name for name in (
    "reader_still_uses_its_read_connection", "mutator_still_requests_write_admission",
)}
NATIVE = N + "test_native_read_changes_no_ticket_or_history_and_preserves_premaintenance_result"
NREADS = {NATIVE + "[" + door + "-" + operation + "]" for door, operation in (
    ("mcp", "list"), ("mcp", "legacy_list"), ("mcp", "board"),
    ("mcp", "search"), ("rest", "board"), ("rest", "search"),
)}
NBOARD = {NATIVE + "[" + door + "-board]" for door in ("mcp", "rest")}
NSEARCH = {NATIVE + "[" + door + "-search]" for door in ("mcp", "rest")}
INCLUDED = N + "test_native_include_archived_projects_the_same_deadline_as_physical_sweep"
NINCLUDED = {INCLUDED + "[" + door + "-" + operation + "]" for door, operation in (
    ("mcp", "list"), ("mcp", "legacy_list"), ("mcp", "board"),
    ("mcp", "search"), ("rest", "board"), ("rest", "search"),
)}
IBOARD = {INCLUDED + "[" + door + "-board]" for door in ("mcp", "rest")}
ISEARCH = {INCLUDED + "[" + door + "-search]" for door in ("mcp", "rest")}
ILIST = {INCLUDED + "[mcp-" + operation + "]" for operation in ("list", "legacy_list")}
NDETAIL = {N + "test_native_detail_projects_due_deadline_before_and_after_physical_sweep[" + door + "]"
           for door in ("mcp", "rest")}
WORD = N + "test_native_null_vector_search_keeps_word_semantics_before_and_after_backfill"
WPOS = {WORD + "[needles-expected0-" + door + "]" for door in ("mcp", "rest")}
WNEG = {WORD + "[need-expected1-" + door + "]" for door in ("mcp", "rest")}
TWIN = {N + "test_native_null_and_indexed_twins_rank_identically"}
WRITES = {U + "test_successful_write_runs_both_throttled_maintenance_kinds[" + op + "]"
          for op in ("create", "append", "update", "move", "close")}
WRITES |= {N + "test_native_successful_write_runs_physical_archive_and_backfill[" + door + "]"
           for door in ("mcp", "rest")}


def cuts():
    listed = {
        U + "test_mcp_read_never_runs_archive_or_backfill[ticket_read-arguments0]",
        U + "test_mcp_read_never_runs_archive_or_backfill[ticket-arguments1]",
        U + "test_direct_service_read_never_runs_maintenance[list]",
        NATIVE + "[mcp-list]", NATIVE + "[mcp-legacy_list]",
    } | ILIST
    boarded = {U + "test_mcp_read_never_runs_archive_or_backfill[ticket_board-arguments2]",
               U + "test_direct_service_read_never_runs_maintenance[board]"} | NBOARD | IBOARD
    searched = {U + "test_mcp_read_never_runs_archive_or_backfill[ticket_search-arguments3]",
                U + "test_direct_service_read_never_runs_maintenance[search]"} | NSEARCH | ISEARCH | WPOS | WNEG | TWIN
    return [
        ("list_archives_on_read", "stompy_ticketing/ticket_listing.py",
         "        _bound_list(conn)\n        return _list_rows",
         "        _bound_list(conn)\n        service.archive_stale_tickets(conn, schema)\n        return _list_rows", listed),
        ("board_archives_on_read", "stompy_ticketing/board_view.py",
         "        cur = conn.cursor()\n        conditions:",
         "        self.archive_stale_tickets(conn, schema)\n        cur = conn.cursor()\n        conditions:", boarded),
        ("search_archives_on_read", "stompy_ticketing/ticket_search.py",
         "    cur = conn.cursor()\n    tsquery_param",
         "    service.archive_stale_tickets(conn, schema)\n    cur = conn.cursor()\n    tsquery_param", searched),
        ("search_repairs_on_read", "stompy_ticketing/ticket_search.py",
         "    cur = conn.cursor()\n    tsquery_param",
         "    service._backfill_null_tsvectors(conn, schema)\n    cur = conn.cursor()\n    tsquery_param",
         searched | {U + "test_search_has_parameterized_read_time_fallback_for_null_vectors"}),
        ("stale_rule_ignored", "stompy_ticketing/read_queries.py",
         'active = "archived_at IS NULL AND NOT (" + stale + ")"',
         'active = "archived_at IS NULL AND (true OR (" + stale + "))"', NREADS | WPOS),
        ("logical_archive_count_ignored", "stompy_ticketing/read_queries.py",
         'archived = "archived_at IS NOT NULL OR (" + stale + ")"',
         'archived = "archived_at IS NOT NULL AND (true OR (" + stale + "))"', NBOARD | IBOARD),
        ("null_vector_match_disabled", "stompy_ticketing/read_queries.py",
         '"(content_tsvector IS NULL AND ("',
         '"(content_tsvector IS NULL AND false AND ("', NSEARCH | ISEARCH | WPOS | TWIN),
        ("null_vector_rank_lost", "stompy_ticketing/ticket_search.py",
         "coalesce(title, '') || ' ' || coalesce(description, '')",
         "''", NSEARCH | ISEARCH | WPOS | TWIN),
        ("ttl_boundary_archived_early", "stompy_ticketing/read_queries.py",
         '"closed_at IS NOT NULL AND closed_at < %s "',
         '"closed_at IS NOT NULL AND closed_at <= %s "', NREADS | WPOS),
        ("write_archive_disabled", "stompy_ticketing/write_maintenance.py",
         "    sweep_if_due(service, conn, schema)",
         "    sweep_if_due(service, conn, schema) if False else None", WRITES),
        ("write_backfill_disabled", "stompy_ticketing/write_maintenance.py",
         "lambda: service._backfill_null_tsvectors(conn, schema) >= service.TSVECTOR_BACKFILL_LIMIT",
         "lambda: 0 >= service.TSVECTOR_BACKFILL_LIMIT", WRITES),
        ("maintenance_runs_for_missing_write", "stompy_ticketing/write_maintenance.py",
         "        if result is not None:", "        if True:",
         {U + "test_missing_ticket_write_does_not_run_maintenance"}),
        ("maintenance_runs_before_write_admission", "stompy_ticketing/write_maintenance.py",
         "        result = fn(service, conn, schema, *args, **kwargs)",
         "        maintain(service, conn, schema)\n        result = fn(service, conn, schema, *args, **kwargs)",
         {U + "test_control_refused_write_does_not_run_maintenance",
          U + "test_missing_ticket_write_does_not_run_maintenance"}),
        ("automatic_deadline_projection_lost", "stompy_ticketing/ticket_projection.py",
         'archived_at=projected_archived_at(row),', 'archived_at=row.get("archived_at"),',
         NINCLUDED | NDETAIL | {U + "test_archival_projection_is_due_deadline_and_never_mutates_row[resolved-1.0-None-1209601.0]"}),
        ("physical_archive_uses_now_not_due_deadline", "stompy_ticketing/stale_archive.py",
         "SET archived_at = closed_at + %s",
         "SET archived_at = extract(epoch from CURRENT_TIMESTAMP) + (%s * 0)",
         NREADS | NINCLUDED | NDETAIL
         | {N + "test_native_successful_write_runs_physical_archive_and_backfill[" + door + "]" for door in ("mcp", "rest")}),
        ("projection_archives_exact_boundary_early", "stompy_ticketing/read_queries.py",
         'and closed < time.time() - STALE_TTL_SECONDS:',
         'and closed <= time.time() - STALE_TTL_SECONDS:',
         NINCLUDED | {U + "test_archival_projection_is_due_deadline_and_never_mutates_row[resolved-1698790400.0-None-None]"}),
        ("list_tie_order_depends_on_heap", "stompy_ticketing/ticket_listing.py",
         "updated_at DESC, id DESC", "updated_at DESC", ILIST),
        ("search_tie_order_depends_on_heap", "stompy_ticketing/ticket_search.py",
         "ORDER BY rank DESC, updated_at DESC, id DESC", "ORDER BY rank DESC", ISEARCH),
    ]


def run(repo, directory, label, failures, universe=None):
    xml = directory / (label + ".xml")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *TARGETS, "-q", "-p", "no:cacheprovider",
         "--junitxml=" + str(xml)], cwd=repo,
        env={**os.environ, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, text=True, timeout=90,
    )
    assert xml.exists(), result.stdout + result.stderr
    rows = list(ET.parse(xml).iter("testcase"))  # nosec B314: this invocation's private pytest report
    names = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows}
    failed = {r.attrib["classname"] + "::" + r.attrib["name"] for r in rows
              if r.find("failure") is not None}
    assert result.returncode == (1 if failures else 0), (label, result.stdout, result.stderr)
    assert failed == failures, (label, sorted(failed), sorted(failures), result.stdout)
    assert not [r for r in rows if r.find("error") is not None or r.find("skipped") is not None]
    assert len(rows) == len(names) and CONTROLS <= names - failed
    assert universe is None or universe == names, (label, names ^ universe)
    print(json.dumps({"cut": label, "pytest_exit": result.returncode,
                      "failed": sorted(failed), "green_controls": sorted(CONTROLS),
                      "every_other_case_green": True}), flush=True)
    return names


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=[cut[0] for cut in cuts()])
    selected = parser.parse_args().only
    assert os.environ.get("STOMPY_TICKETING_TEST_PG_DSN") or os.environ.get("TEST_DATABASE_URL"), (
        "Explicit disposable loopback PG required; native cases may never skip in RED"
    )
    original = {path: (ROOT / path).read_bytes() for _, path, *_ in cuts()}
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in original.items()}
    with tempfile.TemporaryDirectory(prefix="red3938-maintenance-") as temporary:
        directory = Path(temporary)
        repo = directory / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*",
        ))
        universe = run(repo, directory, "green", set())
        for label, path, before, after, failures in cuts():
            if selected and label != selected:
                continue
            source = original[path].decode()
            assert source.count(before) == 1, (label, "decision needle changed")
            changed = source.replace(before, after, 1)
            assert api(source) == api(changed), (label, "imports/signatures changed")
            try:
                (repo / path).write_text(changed)
                run(repo, directory, label, failures, universe)
            finally:
                (repo / path).write_bytes(original[path])
        run(repo, directory, "restored", set(), universe)
    assert all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == sha
               for path, sha in hashes.items())
    print("PASS: exact named decision reverts, pytest exit1; all other cases GREEN; original files unchanged")


if __name__ == "__main__":
    main()
