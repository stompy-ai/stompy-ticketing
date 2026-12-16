"""Restore the incomplete zero-row check and require both named failures on local PG."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

from psycopg2.extensions import parse_dsn

root = Path(__file__).resolve().parents[2]
if parse_dsn(os.environ["STOMPY_TICKETING_TEST_PG_DSN"]).get("host") not in {
    "127.0.0.1",
    "localhost",
    "::1",
}:
    raise SystemExit("Use disposable loopback PG")

with tempfile.TemporaryDirectory() as tmp:
    cwd = Path(tmp)
    for folder in ("stompy_ticketing", "tests"):
        shutil.copytree(
            root / folder, cwd / folder, ignore=shutil.ignore_patterns("__pycache__")
        )
    module = cwd / "stompy_ticketing" / "service.py"
    source = module.read_text()
    guard = "if updated_row is None:"
    assert source.count(guard) == 1
    module.write_text(
        source.replace(
            guard,
            'if updated_row is None and (expected_updated_at is not None or "description" in updates):',
        )
    )
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/test_4190_type_move.py",
            "--junitxml=result.xml",
        ],
        cwd=cwd,
        env=dict(os.environ, PYTHONPATH=tmp),
        capture_output=True,
    )
    assert run.returncode == 1, (run.stdout, run.stderr)
    cases = list(ElementTree.parse(cwd / "result.xml").iter("testcase"))
    assert all(c.find("error") is None and c.find("skipped") is None for c in cases)
    failed = {c.get("name") for c in cases if c.find("failure") is not None}
    assert failed == {
        "test_type_edit_losing_to_move_returns_conflict_without_phantom_history",
        "test_status_guard_miss_rolls_back_before_history",
    }, failed
    assert {c.get("name") for c in cases} == failed | {
        "test_uncontended_type_edit_records_one_change"
    }
    print("Reverted type conflict guard, exit 1", sorted(failed))
