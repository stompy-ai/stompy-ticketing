"""Each approved legacy guard still fails when its original protection is lost."""

import argparse
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import red_3938_read_maintenance as proof

ROOT = Path(__file__).resolve().parents[2]
N = proof.N
READS = proof.NREADS
INCLUDED = proof.NINCLUDED


def case(module, name):
    return "tests." + module + "::" + name


def targets(names):
    result = []
    for name in sorted(names):
        module, function = name.split("::", 1)
        parts = module.split(".")
        for size in range(len(parts), 0, -1):
            path = "/".join(parts[:size]) + ".py"
            if (ROOT / path).exists():
                result.append(path + "::" + "::".join(parts[size:] + [function]))
                break
        else:
            raise AssertionError(name)
    return result


def cuts():
    bounded = "test_bounded_board_3284.TestStaleSweepIsThrottled"
    swept = "test_read_sweep_3288.TestListAndSearchShareTheBoardThrottle"
    backfill = "test_search_backfill_3290.TestSearchBackfillIsThrottled"
    within = {case(module, name) for module, name in (
        (bounded, "test_second_board_read_within_the_window_does_not_sweep"),
        (bounded, "test_board_read_after_the_window_sweeps_again"),
        (swept, "test_second_list_within_the_window_does_not_sweep"),
        (swept, "test_second_search_within_the_window_does_not_sweep"),
        (swept, "test_board_list_and_search_share_one_window"),
        (backfill, "test_second_search_within_the_window_does_not_backfill"),
        (backfill, "test_search_after_the_window_backfills_again"),
        (backfill, "test_the_backfill_window_is_its_own_not_the_sweeps"),
    )}
    databases = {case(bounded, "test_window_is_per_schema_and_per_database")}
    schemas = databases | {
        case(swept, "test_list_window_is_per_schema"), case(backfill, "test_window_is_per_schema"),
    }
    full_batch = {case(backfill, "test_a_full_batch_rearms_so_a_backlog_still_drains_per_search")}
    integrated = {case("test_service.TestSearchTicketsBackfillIntegration", "test_should_call_backfill_before_search")}
    atomic = {case("test_concurrency_1579.TestAppendDescription", "test_append_is_one_atomic_update_that_bumps_updated_at")}
    append_history = {case("test_concurrency_1579.TestAppendDescription", "test_append_records_history_with_the_appended_text_only")}
    move_history = {case("test_in_progress_back", "test_move_in_progress_to_backlog_records_history")}
    hashes = {case("test_duplicate_hints_2455", "test_content_hash_is_the_one_formula_create_writes")}
    authors = {case("test_ticket_authors_1594.TestServiceWritesTheFiler", "test_create_inserts_created_by")}
    payload = "test_ticket_payloads_1923_1895_1908."
    body = {case(payload + cls, name) for cls, name in (
        ("TestListAndSearchReturnCards", "test_list_fields_full_keeps_the_body"),
        ("TestListAndSearchReturnCards", "test_search_default_rows_are_cards"),
        ("TestListAndSearchReturnCards", "test_search_fields_full_keeps_the_body"),
        ("TestRestSearchFields", "test_search_defaults_to_cards"),
        ("TestRestSearchFields", "test_search_fields_full_returns_the_body"),
    )}
    preview = {case(payload + "TestListAndSearchReturnCards", "test_list_default_rows_are_cards")}
    parked = {case("test_parked_1746.TestBoardHidesParked", "test_board_type_filter_excludes_parked_with_that_types_terminals")}
    grep = {case("test_ticket_grep_contract_462", "test_all_list_queries_bind_the_same_title_predicate")}
    row_cap = {case("test_bounded_board_3284.TestBoardIsBoundedInSql", name) for name in (
        "test_kanban_fetches_at_most_limit_rows_per_column", "test_compact_is_bounded_and_names_six_columns",
    )}
    catalog = {case("test_board_old_table_3284", "test_board_reads_a_table_without_the_lease_columns[" + field + "]")
               for field in ("card", "full")}
    native_columns = {name for name in READS | INCLUDED if any(
        name.endswith("[" + suffix + "]") for suffix in ("mcp-list", "mcp-legacy_list", "mcp-board", "rest-board")
    )}
    assignee = {case("test_board_assignee_priority_3551", "test_assignee_filters_trimmed_and_case_insensitive_3551")}
    priority = {case("test_board_assignee_priority_3551", "test_priority_filters_every_board_query_3551")}
    compact = {case("test_cluster_c_fixes.TestBug173BoardLinks", "test_compact_view_skips_link_fetch")}
    return [
        ("write_throttle_disabled", "stompy_ticketing/stale_archive.py",
         "if last is not None and now - last < SWEEP_INTERVAL_SECONDS:",
         "if False and last is not None and now - last < SWEEP_INTERVAL_SECONDS:", within, within),
        ("write_throttle_loses_database_identity", "stompy_ticketing/stale_archive.py",
         "key, now = (kind, database, schema), _clock()",
         'key, now = (kind, ("ignored",), schema), _clock()', databases, databases),
        ("write_throttle_loses_schema_identity", "stompy_ticketing/stale_archive.py",
         "key, now = (kind, database, schema), _clock()",
         'key, now = (kind, database, "ignored_schema"), _clock()', schemas,
         schemas | {N + "test_native_successful_write_runs_physical_archive_and_backfill[rest]"}),
        ("full_batch_no_longer_rearms", "stompy_ticketing/stale_archive.py",
         "_last_sweep.pop(key, None)", "_last_sweep.get(key, None)", full_batch, full_batch),
        ("write_backfill_integration_lost", "stompy_ticketing/write_maintenance.py",
         "lambda: service._backfill_null_tsvectors(conn, schema) >= service.TSVECTOR_BACKFILL_LIMIT",
         "lambda: 0 >= service.TSVECTOR_BACKFILL_LIMIT", integrated,
         integrated | {N + "test_native_successful_write_runs_physical_archive_and_backfill[" + door + "]" for door in ("mcp", "rest")}),
        ("atomic_append_does_not_bump_updated_at", "stompy_ticketing/service.py",
         "END,\n                    updated_at = %s\n                WHERE id = %s",
         "END,\n                    created_at = %s\n                WHERE id = %s", atomic, atomic),
        ("append_history_loses_appended_field", "stompy_ticketing/service.py",
         '(ticket_id, "description_appended", None, text, changed_by, now)',
         '(ticket_id, "description", None, text, changed_by, now)', append_history, append_history),
        ("move_history_loses_writer", "stompy_ticketing/service.py",
         '(ticket_id, "status", current_status, target_status, changed_by, now)',
         '(ticket_id, "status", current_status, target_status, None, now)', move_history, move_history),
        ("create_hash_ignores_body", "stompy_ticketing/service.py",
         "content_hash = duplicate_content_hash(data.title, data.description)",
         "content_hash = duplicate_content_hash(data.title, None)", hashes, hashes),
        ("create_loses_filer_identity", "stompy_ticketing/service.py",
         "changed_by,  # the filer (STOMPY-1594)", "None,  # the filer (STOMPY-1594)", authors, authors),
        ("full_and_search_card_bodies_lost", "stompy_ticketing/ticket_projection.py",
         'description=row.get("description"),', "description=None,", body, body),
        ("list_card_preview_lost", "stompy_ticketing/ticket_projection.py",
         'card.description_preview = row.get("description_preview")', "card.description_preview = None", preview, preview),
        ("queue_exclusion_loses_type", "stompy_ticketing/board_view.py",
         "hidden = get_hidden_statuses(type_filter)", "hidden = get_hidden_statuses(None)", parked, parked),
        ("glob_matches_wrong_field", "stompy_ticketing/ticket_listing.py",
         "where_clauses.append('title COLLATE \"C\" ~ %s')",
         "where_clauses.append('description COLLATE \"C\" ~ %s')", grep, grep),
        ("board_reads_more_than_requested_cap", "stompy_ticketing/board_view.py",
         "        names = COMPACT_COLUMNS if is_compact else CARD_COLUMNS",
         "        effective_limit = effective_limit + 1000 if effective_limit else None\n        names = COMPACT_COLUMNS if is_compact else CARD_COLUMNS", row_cap, row_cap),
        ("board_names_missing_optional_columns", "stompy_ticketing/board_view.py",
         "if present is None or name in present:", "if True or present is None or name in present:",
         catalog, catalog | native_columns),
        ("board_ignores_assignee", "stompy_ticketing/board_view.py",
         "if assignee:", "if False and assignee:", assignee, assignee),
        ("board_ignores_priority", "stompy_ticketing/board_view.py",
         "if priority:", "if False and priority:", priority, priority),
        ("compact_loads_card_links", "stompy_ticketing/board_view.py",
         'is_compact = view == "compact"', "is_compact = False", compact, compact),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=[cut[0] for cut in cuts()])
    selected = parser.parse_args().only
    assert os.environ.get("STOMPY_TICKETING_TEST_PG_DSN") or os.environ.get("TEST_DATABASE_URL")
    original = {path: (ROOT / path).read_bytes() for _, path, *_ in cuts()}
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in original.items()}
    with tempfile.TemporaryDirectory(prefix="red3938-foreign-") as temporary:
        directory = Path(temporary)
        repo = directory / "repo"
        shutil.copytree(ROOT, repo, ignore=shutil.ignore_patterns(
            ".git", ".venv*", "build", "dist", "*.egg-info", "__pycache__", "*.pyc", ".pytest_cache", "wt-*",
        ))
        for label, path, before, after, guards, failures in cuts():
            if selected and label != selected:
                continue
            proof.TARGETS = ["tests/test_3938_read_annotations.py", "tests/test_3938_read_maintenance_pg.py", *targets(guards)]
            source = original[path].decode()
            assert source.count(before) == 1, label
            changed = source.replace(before, after, 1)
            assert proof.api(source) == proof.api(changed), (label, "imports/signatures changed")
            universe = proof.run(repo, directory, label + "_green", set())
            try:
                (repo / path).write_text(changed)
                proof.run(repo, directory, label, failures, universe)
            finally:
                (repo / path).write_bytes(original[path])
            proof.run(repo, directory, label + "_restored", set(), universe)
    assert all(hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == sha for path, sha in hashes.items())
    print("PASS: every selected legacy protection RED by exact name; all unaffected cases GREEN; originals unchanged")


if __name__ == "__main__":
    main()
