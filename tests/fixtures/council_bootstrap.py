"""Use explicit compatibility substitutes for the offline orchestration fixtures."""

from __future__ import annotations

import contextlib
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/council.py"
FIXTURE = Path(__file__).with_name("fake_cli.py").resolve()
BOOTSTRAP = Path(__file__).resolve()


def fixture_compatibility(command, state, source_env, *, adapter, probe,
                          profile=None, cancel_event=None):
    versions = {"opencode": "2.4.4", "gemini": "0.72.0"}
    if adapter not in versions or len(command) < 3 or Path(command[1]).resolve() != FIXTURE or command[2] != adapter:
        raise AssertionError("The compatibility substitute accepts only the selected test CLI process.")
    return {"version": versions[adapter],
            "compatibility": {"status": "test_fixture", "cached": False}}


def fixture_guard(_metadata):
    return contextlib.nullcontext()


def main():
    sys.path.insert(0, str(ROOT / "scripts"))
    from council_runtime import compatibility

    actual_popen = subprocess.Popen

    def launch(argv, *args, **kwargs):
        selected = argv
        if isinstance(argv, list) and len(argv) > 4 and argv[3:5] == [str(SCRIPT), "_worker"]:
            selected = [*argv[:3], str(BOOTSTRAP), *argv[4:]]
        return actual_popen(selected, *args, **kwargs)

    with (patch.object(compatibility, "ensure", side_effect=fixture_compatibility),
          patch.object(compatibility, "execution_guard", side_effect=fixture_guard),
          patch.object(subprocess, "Popen", side_effect=launch)):
        runpy.run_path(str(SCRIPT), run_name="__main__")


if __name__ == "__main__":
    main()
