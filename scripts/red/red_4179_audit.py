"""Run only on disposable loopback PG. Every cut checks exact named failures."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
FILE = "tests/test_4179_audit.py"
CONTROLS = {"test_valid_step_control[mcp]", "test_valid_step_control[rest]", "test_park_controls"}


def both(name):
    return {f"test_{name}[{door}]" for door in ("mcp", "rest")}


CUTS = [
    (
        "restore_edge_check",
        "service.py",
        "if target_status in valid:",
        'if target_status in STATE_MACHINES[ticket_type]["transitions"].get(current_status, []):',
        both("direct_and_reopen")
        | {
            "test_batch_preview_and_confirm",
            "test_every_type_valid_target_and_only_those",
            "test_close_is_one_event",
            "test_batch_close_has_no_synthetic_steps",
            "test_move_park_from_terminal_and_reopen",
        },
    ),
    (
        "omit_snapshot_links",
        "ticket_audit.py",
        "Json(snap)",
        "Json(dict(snap, links=[]))",
        both("delete_snapshot"),
    ),
    (
        "ignore_expected_updated_at",
        "ticket_audit.py",
        "if expected_updated_at is not None and",
        "if False and",
        both("stale_confirm_and_missing_actor"),
    ),
    (
        "allow_unauthorized_history",
        "ticket_audit.py",
        "if authorize is None or authorize(project, schema, conn) is not True:",
        "if False:",
        both("history_requires_owner_or_admin"),
    ),
    (
        "premature_commit",
        "ticket_transition.py",
        "        result = service.append_description(",
        "        conn.commit()\n        result = service.append_description(",
        {"test_note_and_status_roll_back_together"},
    ),
]


def verify(repo, label, expected):
    report = repo.parent / f"{label}.xml"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            FILE,
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
        ],
        cwd=repo,
        env=dict(os.environ, PYTHONPATH=str(repo), PYTHONDONTWRITEBYTECODE="1"),
        timeout=120,
        capture_output=True,
        text=True,
    )
    assert report.exists(), (proc.stdout, proc.stderr)
    cases = list(ElementTree.parse(report).iter("testcase"))
    names = {case.attrib["name"] for case in cases}
    failures = {case.attrib["name"] for case in cases if case.find("failure") is not None}
    assert proc.returncode == int(bool(expected)), proc.stdout + proc.stderr
    assert not any(
        case.find("error") is not None or case.find("skipped") is not None for case in cases
    )
    assert failures == expected, (label, failures, expected, proc.stdout)
    assert len(names) == len(cases) and CONTROLS <= names - failures
    print(
        label,
        proc.returncode,
        "failed",
        sorted(failures),
        "passed",
        len(names - failures),
        flush=True,
    )
    return names


if __name__ == "__main__":
    if not os.environ.get("STOMPY_TICKETING_TEST_PG_DSN"):
        raise SystemExit("Set STOMPY_TICKETING_TEST_PG_DSN to disposable loopback PG")
    with tempfile.TemporaryDirectory(prefix="red-4179-") as tmp:
        repo = Path(tmp) / "repo"
        for package in ("tests", "stompy_ticketing"):
            shutil.copytree(
                ROOT / package, repo / package, ignore=shutil.ignore_patterns("__pycache__")
            )
        shutil.copy(ROOT / "pyproject.toml", repo)
        green = verify(repo, "green", set())
        for label, module, old, new, expected in CUTS:
            path = repo / "stompy_ticketing" / module
            data = path.read_text()
            assert data.count(old) == 1, (module, old)
            path.write_text(data.replace(old, new))
            assert verify(repo, label, expected) == green
            path.write_text(data)
