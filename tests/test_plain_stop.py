import os
import subprocess
import sys
from pathlib import Path


def test_a_refusal_is_a_sentence(tmp_path):
    here = Path(__file__).resolve().parents[1]
    paths = [str(here), str(here.parent / "local-tape-transcriber"), os.environ.get("PYTHONPATH", "")]
    (tmp_path / "not a database.db").write_text("just words", encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "rcc", *["search", "--db", str(tmp_path / "not a database.db"), "--q", "a"]], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(paths)})
    assert done.returncode == 2
    assert done.stderr.startswith("STOPPED: ") and "Traceback" not in done.stderr
