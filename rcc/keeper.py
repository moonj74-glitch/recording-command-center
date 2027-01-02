"""Keeps the Plaud program running with no window, and tells whether it is on. Claude, 2026-12-25.

  pythonw -m rcc.keeper run       what Windows starts at sign-in; starts the program again if it stops
  python  -m rcc.keeper status    is it on, when did it last look, and why it stopped
  python  -m rcc.keeper on | off
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

from .database_lock import DatabaseLock

HOME = Path.home() / "Plaud Recordings"
SHARED = Path.home() / "Dropbox" / "AAA - Music Videos" / "AI TESTS" / "18 Plaud Transcripts" / "_START HERE - Plaud recordings.txt"
SHORTCUT = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/Plaud Recordings.lnk"
AGAIN = 60  # seconds before a stopped program is started again
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def held(path: Path) -> bool:
    """Is another program holding this lock?"""
    try:
        DatabaseLock(path).acquire().release()
        return False
    except RuntimeError:
        return True


def why(home: Path) -> str:
    """The last thing the program printed before it stopped."""
    try:
        lines = (home / "log.txt").read_text(encoding="utf-8", errors="replace").replace("^C", "").split("\n")
    except OSError:
        return ""
    return next((x.strip() for x in reversed(lines) if x.strip()), "")


def run(home: Path, again: float = AGAIN, times: int | None = None) -> int:
    try:
        lock = DatabaseLock(home / "keeper").acquire()
    except RuntimeError:
        return 0  # one keeper is enough
    try:
        (home / "keeper.pid").write_text(str(os.getpid()))
        while times is None or times > 0:
            # The program's own lock turns a second one away, so a copy in an old window is left alone.
            if not held(home / "Sound"):
                code = subprocess.run(["cmd", "/c", str(home / "run-plaud.cmd")], creationflags=NO_WINDOW,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
                with open(home / "keeper-log.txt", "a", encoding="utf-8") as log:
                    log.write(f"{dt.datetime.now():%Y-%m-%d %H:%M} stopped (code {code}) {why(home)}\n")
            times = None if times is None else times - 1
            time.sleep(again)
        return 0
    finally:
        lock.release()


def status(home: Path, shared: Path) -> str:
    if held(home / "Sound"):
        try:
            looked = shared.read_text(encoding="utf-8").splitlines()[1]
        except (OSError, IndexError):
            looked = "It has not written its list yet."
        return f"Plaud is ON.\n{looked}"
    if held(home / "keeper"):
        return f"Plaud stopped and will be started again within a minute.\nIts last words: {why(home) or 'none'}"
    return f"Plaud is OFF. New recordings are not coming in.\nIts last words: {why(home) or 'none'}"


def off(home: Path) -> str:
    if held(home / "keeper"):
        pid = (home / "keeper.pid").read_text().strip()
        subprocess.run(["taskkill", "/T", "/F", "/PID", pid], capture_output=True, creationflags=NO_WINDOW)
        time.sleep(1)
    if held(home / "Sound"):
        return "Plaud is still ON, in a window of its own. Close that window to turn it off."
    return "Plaud is OFF. It comes on again the next time you sign in to Windows."


def on(home: Path, shortcut: Path) -> str:
    if held(home / "Sound"):
        return "Plaud was already ON."
    waits = 30
    if held(home / "keeper"):
        waits += AGAIN  # it may be in the pause before it starts Plaud again
    else:
        # Windows itself starts it: a program started from here ends when the app that asked for it ends.
        subprocess.Popen(["explorer.exe", str(shortcut)])
    for _ in range(int(waits * 2)):
        if held(home / "Sound"):
            return "Plaud is ON."
        time.sleep(.5)
    return f"Plaud did not start.\nIts last words: {why(home) or 'none'}"


def main(argv: list[str]) -> int:
    word = argv[0] if argv else ""
    if word == "run":
        return run(HOME)
    said = {"status": lambda: status(HOME, SHARED), "off": lambda: off(HOME), "on": lambda: on(HOME, SHORTCUT)}.get(word)
    print(said() if said else __doc__)
    return 0 if said else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
