"""Revert each receipt decision in a private copy and compare exact failures."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

root = Path(__file__).resolve().parents[2]
test = "tests/test_4178_create_identity.py"
missing = {"test_create_matches_get[51]", "test_create_matches_get[5692]"}
if os.getenv("STOMPY_TICKETING_TEST_PG_DSN"):
    missing.add("test_real_receipts_follow_the_authenticated_filer")
for before, after, expected in [
    ("creator=creator", "creator=None", missing),
    ("personal_actor_func() is True", "True", {"test_delegated_actor_hidden[project-key]"}),
    ("and result.created_by == actor", "and True", {"test_unverified_creator_hidden[51-5692]"}),
]:
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for directory in ("tests", "stompy_ticketing"):
            shutil.copytree(root / directory, cwd / directory, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(root / "pyproject.toml", cwd)
        module = cwd / "stompy_ticketing" / ("mcp_tools.py" if before == "creator=creator" else "ticket_answers.py")
        source = module.read_text()
        assert source.count(before) == 1
        module.write_text(source.replace(before, after))
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test, "--junitxml=result.xml"],
            cwd=cwd, env=dict(os.environ, PYTHONPATH=tmp), capture_output=True,
        )
        assert run.returncode == 1, (run.stdout, run.stderr)
        cases = list(ElementTree.parse(cwd / "result.xml").iter("testcase"))
        assert len(cases) == 8 and all(c.find("error") is None for c in cases)
        failed = {c.get("name") for c in cases if c.find("failure") is not None}
        assert failed == expected, failed
        assert all(c.find("skipped") is None for c in cases if not c.get("name").startswith("test_real"))
        print(before, "exit 1", sorted(failed))
