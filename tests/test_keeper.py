"""The Plaud program runs with no window, comes back if it stops, and says why it stopped. Stand-in program only."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rcc import keeper

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")
ROOT = Path(__file__).resolve().parent.parent
PROGRAM = """import sys, time
sys.path.insert(0, r"{root}")
from pathlib import Path
from rcc.database_lock import DatabaseLock
home = Path(r"{home}")
lock = DatabaseLock(home / "Sound").acquire()
with open(home / "starts.txt", "a") as f: f.write("x")
time.sleep({seconds})
print("rcc plaud: a made-up reason")
sys.exit(1)
"""


def folder(tmp_path, seconds):
    home = tmp_path / "Plaud Recordings"
    (home / "Sound").mkdir(parents=True)
    (home / "program.py").write_text(PROGRAM.format(root=ROOT, home=home, seconds=seconds))
    (home / "run-plaud.cmd").write_text(f'@"{sys.executable}" "{home}\\program.py" >> "{home}\\log.txt" 2>&1\n')
    return home


def wait_for(check, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(.2)
    return False


def test_it_comes_back_and_says_why_it_stopped(tmp_path):
    home = folder(tmp_path, 0)
    assert keeper.run(home, again=0, times=2) == 0
    assert (home / "starts.txt").read_text() == "xx"
    assert (home / "keeper-log.txt").read_text().count("stopped (code 1) rcc plaud: a made-up reason") == 2
    said = keeper.status(home, home / "no list")
    assert said.startswith("Plaud is OFF") and "a made-up reason" in said


def test_on_status_off(tmp_path):
    home = folder(tmp_path, 60)
    shared = home / "list.txt"
    shared.write_text("PLAUD RECORDINGS - START HERE\nLast check: made up.\n")
    start = [sys.executable, "-c", f"import sys; sys.path.insert(0, r'{ROOT}'); from pathlib import Path; from rcc import keeper; keeper.run(Path(r'{home}'))"]
    child = subprocess.Popen(start, creationflags=keeper.NO_WINDOW)
    try:
        assert wait_for(lambda: keeper.held(home / "Sound"))
        assert keeper.status(home, shared) == "Plaud is ON.\nLast check: made up."
        assert keeper.on(home, home / "no shortcut") == "Plaud was already ON."
        assert keeper.run(home) == 0  # a second keeper goes away at once
        assert keeper.off(home).startswith("Plaud is OFF")
        assert not keeper.held(home / "keeper")
    finally:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(child.pid)], capture_output=True)


def test_a_copy_in_its_own_window_is_left_alone(tmp_path):
    home = folder(tmp_path, 60)
    lock = keeper.DatabaseLock(home / "Sound").acquire()
    try:
        assert keeper.run(home, again=0, times=1) == 0
        assert not (home / "starts.txt").exists()
        assert "Close that window" in keeper.off(home)
    finally:
        lock.release()
