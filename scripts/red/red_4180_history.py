"""Neuter the audit decisions in isolated copies, keeping interfaces and SQL writers."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

root = Path(__file__).resolve().parents[2]
assert os.getenv("STOMPY_TICKETING_TEST_PG_DSN"), "Use a disposable local PostgreSQL database"
doors = ("rest", "mcp")
controls = {"test_read_only", "test_locked_read"}
edges = {
    f"test_edges[{op}-{kind}-{door}]"
    for op in ("link", "unlink")
    for kind in ("ticket", "context")
    for door in doors
}
leases = {
    f"test_lease[{op}]"
    for op in ("claim", "renew", "claim_next", "release", "takeover", "takeover_next")
}
atomic = {f"test_atomic[{op}]" for op in ("create", "link", "unlink", "claim", "release")}
writes = (
    edges
    | leases
    | atomic
    | {"test_created", "test_single_claim", "test_single_unlink", "test_lease_history_via_mcp"}
)
private = {f"test_private_history[{deleted}-{door}]" for deleted in (True, False) for door in doors}
identity = {
    f"test_missing_link_actor[{remove}-{door}]" for remove in (True, False) for door in doors
}
identity.update({"test_missing_create_actor", "test_lease_actor"})
identity.update(
    f"test_holder_without_account_never_writes[{op}]" for op in ("claim", "claim_next", "release")
)
for module, before, after, expected in [
    (
        "history",
        "def record_change(cur, schema, ticket_id, field, before, after, actor, at):",
        "def record_change(cur, schema, ticket_id, field, before, after, actor, at):\n    return",
        writes,
    ),
    (
        "history",
        "def require_actor(actor):",
        "def require_actor(actor):\n    return str(actor or 107)",
        identity,
    ),
    ("ticket_audit", '"claimed_at", "claimed_until", ', "", private),
    ("leases", '"expired" if prior else None', "None", {"test_lease[takeover]"}),
    (
        "leases",
        '"expired" if row.pop("_prior", False) else None',
        "None",
        {"test_lease[takeover_next]"},
    ),
]:
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for directory in ("tests", "stompy_ticketing"):
            shutil.copytree(
                root / directory, cwd / directory, ignore=shutil.ignore_patterns("__pycache__")
            )
        shutil.copy(root / "pyproject.toml", cwd)
        path = cwd / "stompy_ticketing" / (module + ".py")
        source = path.read_text()
        assert source.count(before) == 1, before
        path.write_text(source.replace(before, after))
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/test_4180_history.py",
                "--junitxml=result.xml",
            ],
            cwd=cwd,
            env=dict(os.environ, PYTHONPATH=tmp),
            capture_output=True,
        )
        assert run.returncode == 1, (run.stdout, run.stderr)
        cases = list(ElementTree.parse(cwd / "result.xml").iter("testcase"))
        assert {c.get("name") for c in cases} == writes | private | identity | controls
        assert all(c.find("error") is None and c.find("skipped") is None for c in cases)
        failed = {c.get("name") for c in cases if c.find("failure") is not None}
        assert failed == expected, (failed - expected, expected - failed)
        print(before, "exit 1", sorted(failed))
