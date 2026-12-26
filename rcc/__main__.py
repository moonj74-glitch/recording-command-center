import sqlite3
import sys

from .cli import main

try:
    code = main()
except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:  # a wrong or missing file is told in a sentence, not in code
    print(f"STOPPED: {exc}", file=sys.stderr)
    code = 2  # 1 can mean "finished, with something to read"
sys.exit(code)
