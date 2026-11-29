"""Every schema generator runs on a clean copy and leaves published schemas unchanged."""

import os
import subprocess
import sys
from pathlib import Path
from shutil import copytree

ROOT = Path(__file__).resolve().parents[2]


def test_all_sync_scripts_reproduce_the_published_schemas(tmp_path: Path) -> None:
    copytree(ROOT / "schemas", tmp_path / "schemas")
    copytree(ROOT / "scripts", tmp_path / "scripts")
    # Children inherit this interpreter's import path: sandboxed runners (python -I -S
    # with an injected dependency root) have no site-packages a plain child could find.
    search_path = [str(ROOT / "src"), *(entry for entry in sys.path if entry)]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(search_path)}
    scripts = (tmp_path / "scripts").glob("sync-*.py")
    generators = (tmp_path / "scripts").glob("generate-*.py")
    for script in sorted((*scripts, *generators)):
        completed = subprocess.run(
            (sys.executable, str(script)), capture_output=True, text=True, env=environment
        )
        assert completed.returncode == 0, f"{script.name}: {completed.stderr[-400:]}"
    changed = sorted(
        path.name
        for path in (ROOT / "schemas").glob("*.json")
        if (tmp_path / "schemas" / path.name).read_bytes() != path.read_bytes()
    )
    assert changed == [], f"regenerate with scripts/sync-*.py and scripts/generate-*.py: {changed}"
