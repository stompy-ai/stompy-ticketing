"""Revert the service, MCP and REST decisions independently against local PostgreSQL."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

root = Path(__file__).resolve().parents[2]
if urlparse(os.environ["STOMPY_TICKETING_TEST_PG_DSN"]).hostname not in {
    "127.0.0.1",
    "localhost",
    "::1",
}:
    raise SystemExit("Use disposable loopback PG")
for module, before, after, expected in [
    ("service", "if changed_by != GUARDIAN_ACTOR:", "if True:", "test_guardian_direct_create"),
    (
        "mcp_tools",
        "return None if actor == GUARDIAN_ACTOR else actor",
        "return actor",
        "test_mcp_cannot_claim_guardian",
    ),
    (
        "api_routes",
        "return None if actor == GUARDIAN_ACTOR else actor",
        "return actor",
        "test_rest_cannot_claim_guardian",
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
        assert source.count(before) == 1
        path.write_text(source.replace(before, after))
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/test_4180_guardian.py",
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
        assert failed == {expected}, failed
        assert {c.get("name") for c in cases} == {
            "test_guardian_direct_create",
            "test_mcp_cannot_claim_guardian",
            "test_rest_cannot_claim_guardian",
            *(
                f"test_unrecognized_writer[{name}]"
                for name in ("system:client_error", "ivory-guardian ", "anonymous", "None")
            ),
        }
        print(module, "exit 1", expected)
