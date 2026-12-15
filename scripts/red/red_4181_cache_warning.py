"""Revert the warning and its door attribution in a private copy and compare exact failures."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

root = Path(__file__).resolve().parents[2]
test = "tests/test_4181_cache_warning.py"
def affected(*doors):
    names = {f"test_refresh_after_delete[True-{d}]" for d in doors}
    if os.getenv("STOMPY_TICKETING_TEST_PG_DSN"):
        names.update(f"test_committed_delete_survives_refresh_failure[{d}]" for d in doors)
    return names


for before, after, expected in [
    ('logger.warning(*fields_message("ticket_cache_invalidation_failed", fields), extra=fields)', "return", affected("rest", "mcp")),
    ('"door": door', '"door": "rest"', affected("mcp")),
]:
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        for directory in ("tests", "stompy_ticketing"):
            shutil.copytree(root / directory, cwd / directory, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(root / "pyproject.toml", cwd)
        module = cwd / "stompy_ticketing" / "cache_refresh.py"
        source = module.read_text()
        assert source.count(before) == 1
        module.write_text(source.replace(before, after))
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test, "--junitxml=result.xml"],
            cwd=cwd, env=dict(os.environ, PYTHONPATH=tmp), capture_output=True,
        )
        assert run.returncode == 1, (run.stdout, run.stderr)
        cases = list(ElementTree.parse(cwd / "result.xml").iter("testcase"))
        assert len(cases) == 6 and all(c.find("error") is None for c in cases)
        failed = {c.get("name") for c in cases if c.find("failure") is not None}
        assert failed == expected, failed
        assert all(c.find("skipped") is None for c in cases if not c.get("name").startswith("test_committed"))
        print(before, "exit 1", sorted(failed))
