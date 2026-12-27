# SPDX-License-Identifier: MIT
"""The unit driver must retain failures across its separate execution waves."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("failure", ["none", "web", "python", "coverage"])
def test_unit_waves_keep_failures_and_finish_coverage(tmp_path: Path, failure: str) -> None:
    root = Path(__file__).resolve().parents[2]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("ci.sh", "side_by_side.py"):
        shutil.copyfile(root / "scripts" / name, scripts / name)
    (tmp_path / "web").mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    # Run the real driver and process supervisor with cheap stand-ins for the
    # suites. A Python shard must never start before the web wave has finished.
    commands = {
        "pnpm": 'echo web >> "$TRACE"; touch "$WEB_FINISHED"; '
        '[ "$FAILURE" != web ]',
        "node": 'echo assets >> "$TRACE"',
        "uv": '''case "$*" in
  *pytest*)
    test -f "$WEB_FINISHED" || exit 88
    echo python >> "$TRACE"
    [ "$FAILURE" != python ] ;;
  *"coverage combine"*) echo combine >> "$TRACE" ;;
  *"coverage report"*)
    echo coverage >> "$TRACE"
    [ "$FAILURE" != coverage ] ;;
  *) exit 89 ;;
esac''',
    }
    for name, command in commands.items():
        executable = tools / name
        executable.write_text(f"#!/bin/sh\n{command}\n")
        executable.chmod(0o755)
    trace = tmp_path / "trace"
    result = subprocess.run(
        ["bash", str(scripts / "ci.sh"), "unit"],
        env={
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "WEATHER_CI_IN_CLUSTER": "0",
            "TRACE": str(trace),
            "WEB_FINISHED": str(tmp_path / "web-finished"),
            "FAILURE": failure,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == (0 if failure == "none" else 1), result.stdout + result.stderr
    batches = [part.split("===", 1)[0] for part in result.stdout.split("=== side by side:\n")[1:]]
    assert len(batches) == 2
    assert "pnpm test" in batches[0] and "pytest" not in batches[0]
    assert "pnpm test" not in batches[1] and batches[1].count("pytest") == 3
    steps = trace.read_text().splitlines()
    assert steps[0] == "web"
    assert steps.count("python") == 3
    assert steps.count("assets") == 1
    assert steps[-2:] == ["combine", "coverage"]
