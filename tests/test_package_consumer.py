"""Proofs that RCC consumes local-tape-transcriber as an installed package.

Committed source and tests contain no sibling-checkout sys.path hacks. The
subprocess test below provides a fake `transcriber` module from a scratch
directory and imports RCC against it from an unrelated working directory,
proving the import resolves from wherever the package is installed rather
than from a hardcoded sibling checkout. Vibe Computer Code.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FAKE_TRANSCRIBER = '''\
"""Fake installed transcriber module for the consumer proof. Vibe Computer Code."""
from pathlib import Path

MODEL = Path(__file__).resolve().parent / "models" / "small.en"


def approved(raw, *, exists, folder=False, allow_job=False):
    return Path(raw)


def fail(message):
    raise ValueError(message)


def probe(audio):
    return 1.0


def read_audio(path, start, duration):
    return b""
'''


def test_consumer_sources_have_no_sys_path_hacks():
    for name in ("cli.py", "transcribe.py"):
        source = (REPO_ROOT / "rcc" / name).read_text(encoding="utf-8")
        assert "sys.path" not in source, f"rcc/{name} manipulates sys.path"
        assert "parents[" not in source, f"rcc/{name} reaches into a sibling checkout"


def test_model_path_is_configurable_and_error_text_is_current():
    transcribe_source = (REPO_ROOT / "rcc" / "transcribe.py").read_text(encoding="utf-8")
    assert "t.MODEL" in transcribe_source
    cli_source = (REPO_ROOT / "rcc" / "cli.py").read_text(encoding="utf-8")
    assert "LOCAL_TAPE_TRANSCRIBER_MODEL" in cli_source
    assert "local-tape-transcriber/models" not in cli_source  # stale hardcoded text


def test_imports_and_cli_work_without_sibling_checkout(tmp_path):
    pkg_dir = tmp_path / "scratch-pkg"
    pkg_dir.mkdir()
    (pkg_dir / "transcriber.py").write_text(FAKE_TRANSCRIBER, encoding="utf-8")
    db = tmp_path / "recordings.db"
    program = (
        "import json\n"
        "import transcriber\n"
        "from rcc import cli\n"
        "import rcc.transcribe\n"
        f"rc = cli.main(['stats', '--db', r'{db}'])\n"
        "print('RC', rc)\n"
        "print('TRANSCRIBER', json.dumps(transcriber.__file__))\n"
    )
    env = dict(os.environ)
    # Controlled scratch import path: the fake package directory plus the repo
    # root (for `rcc` itself). No sibling checkout is referenced anywhere.
    env["PYTHONPATH"] = str(pkg_dir) + os.pathsep + str(REPO_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", program], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert "RC 0" in result.stdout
    lines = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
    import json
    transcriber_file = Path(json.loads(lines["TRANSCRIBER"]))
    assert transcriber_file.parent == pkg_dir, (
        f"transcriber resolved from {transcriber_file}, not the scratch install")
