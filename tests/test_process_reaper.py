"""The test process reaper stops only processes under the given directory."""

import subprocess
import sys
from pathlib import Path

from tests.process_reaper import processes_under, reap_processes_under


def test_reaper_stops_detached_children_under_tmp_path_only(tmp_path: Path) -> None:
    inside = tmp_path / "project"
    inside.mkdir()
    script = inside / "sleeper.py"
    script.write_text("import time\ntime.sleep(120)\n")
    child = subprocess.Popen((sys.executable, str(script)), start_new_session=True)
    other = subprocess.Popen((sys.executable, "-c", "import time; time.sleep(120)"))
    try:
        assert child.pid in processes_under(tmp_path)
        assert other.pid not in processes_under(tmp_path)
        assert child.pid in reap_processes_under(tmp_path)
        assert child.wait(timeout=10) is not None
        assert other.poll() is None
    finally:
        for process in (child, other):
            process.kill()
            process.wait(timeout=10)
