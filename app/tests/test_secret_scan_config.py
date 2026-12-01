# SPDX-License-Identifier: MIT
"""The repo gitleaks config has no path allowlist (weather#336).

CI keeps the uv environment outside the checkout, so a planted fake token anywhere in the
tree, a root .venv/ included, must fail the scan; only node_modules/, which gitleaks'
default config skips, is not scanned. The token is joined at runtime, never folded into a
constant, so neither this file nor its bytecode matches.
"""

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# github-pat shape, not a real token
FAKE_TOKEN = "".join(["ghp", "_", *(["A1b2C3d4"] * 4), "E5f6"])


def _scan(tree: Path) -> subprocess.CompletedProcess[str]:
    gitleaks = shutil.which("gitleaks")
    if gitleaks is None:
        if os.environ.get("WEATHER_CI_IN_CLUSTER") == "1":
            pytest.fail("gitleaks must be on PATH in CI")
        pytest.skip("gitleaks is not installed")
    shutil.copy(ROOT / ".gitleaks.toml", tree / ".gitleaks.toml")
    return subprocess.run(
        [
            gitleaks,
            "dir",
            ".",
            "--config",
            ".gitleaks.toml",
            "--redact",
            "--no-banner",
            "--exit-code",
            "1",
        ],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )


def _plant(tree: Path, relative: str) -> None:
    path = tree / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'TOKEN = "{FAKE_TOKEN}"\n')


def _allowlists(config: dict) -> list[dict]:
    lists = config.get("allowlists", [])
    single = config.get("allowlist")
    return [*lists, *([single] if single else [])]


def test_config_has_no_path_allowlist() -> None:
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
    assert all("paths" not in entry for entry in _allowlists(config))


def test_ci_keeps_uv_environment_outside_checkout() -> None:
    assert "UV_PROJECT_ENVIRONMENT=" in (ROOT / "scripts/bootstrap-ci.sh").read_text()


@pytest.mark.parametrize(
    "relative",
    [
        "app/planted.py",
        "web/app/planted.ts",
        "app/.venv/planted.py",
        ".venv/lib/planted.py",
    ],
)
def test_planted_secret_in_scanned_path_fails(tmp_path: Path, relative: str) -> None:
    _plant(tmp_path, relative)
    assert _scan(tmp_path).returncode == 1


@pytest.mark.parametrize(
    "relative",
    [
        "web/node_modules/pkg/planted.js",
        "web/contract-tools/node_modules/pkg/planted.js",
    ],
)
def test_node_modules_is_skipped(tmp_path: Path, relative: str) -> None:
    _plant(tmp_path, relative)
    assert _scan(tmp_path).returncode == 0
