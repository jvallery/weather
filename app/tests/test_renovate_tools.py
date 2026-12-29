# SPDX-License-Identifier: MIT
"""The update bot has to lock and export with the tool versions that CI checks with."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_update_bot_uses_the_pinned_python_and_uv() -> None:
    constraints = json.loads((ROOT / "renovate.json").read_text())["constraints"]
    assert constraints["python"] == (ROOT / ".python-version").read_text().strip()
    assert f"/uv-{constraints['uv']}-py3-" in (ROOT / "scripts/bootstrap_ci.py").read_text()
