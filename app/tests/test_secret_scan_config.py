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


def _git(tree: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(tree), *args], text=True).strip()


def _commit(tree: Path, message: str) -> str:
    _git(tree, "add", ".")
    _git(tree, "commit", "--quiet", "-m", message)
    return _git(tree, "rev-parse", "HEAD")


@pytest.fixture
def history_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir()
    _git(tree, "init", "--quiet", "--initial-branch=main")
    _git(tree, "config", "user.name", "Scan test")
    _git(tree, "config", "user.email", "scan@example.invalid")
    _git(tree, "config", "commit.gpgsign", "false")
    (tree / "scripts").mkdir()
    for name in ("ci.sh", "side_by_side.py"):
        shutil.copy(ROOT / "scripts" / name, tree / "scripts" / name)
    shutil.copy(ROOT / ".gitleaks.toml", tree / ".gitleaks.toml")
    # A historical finding on the base must not leak into the PR-only range.
    _plant(tree, "old.py")
    _commit(tree, "base history")
    (tree / "old.py").unlink()
    _commit(tree, "clean base")
    return tree


def _merge_branch(tree: Path, *, planted: bool = False) -> str:
    _git(tree, "checkout", "--quiet", "-b", "feature")
    if planted:
        _plant(tree, "temporary.py")
    else:
        (tree / "temporary.py").write_text("# harmless temporary file\n")
    _commit(tree, "add temporary file")
    (tree / "temporary.py").unlink()
    (tree / "feature.txt").write_text("feature\n")
    head = _commit(tree, "remove temporary file")
    _git(tree, "checkout", "--quiet", "main")
    (tree / "base.txt").write_text("base advanced\n")
    _commit(tree, "advance base")
    _git(tree, "merge", "--quiet", "--no-ff", "feature", "-m", "test merge")
    return head


def _supply_chain(
    tree: Path,
    tmp_path: Path,
    *,
    context: dict[str, str] | None = None,
    scanner_error: bool = False,
) -> subprocess.CompletedProcess[str]:
    gitleaks = shutil.which("gitleaks")
    if gitleaks is None:
        if os.environ.get("WEATHER_CI_IN_CLUSTER") == "1":
            pytest.fail("gitleaks must be on PATH in CI")
        pytest.skip("gitleaks is not installed")
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    # Isolate only the unrelated license inventory; run the real CI stage and scanner.
    uv = tools / "uv"
    uv.write_text("#!/bin/sh\nexit 0\n")
    uv.chmod(0o755)
    if scanner_error:
        scanner = tools / "gitleaks"
        scanner.write_text(f'#!/bin/sh\n[ "$1" != git ] || exit 42\nexec "{gitleaks}" "$@"\n')
        scanner.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "WEATHER_CI_IN_CLUSTER": "0",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/1/merge",
        "GITHUB_SHA": _git(tree, "rev-parse", "HEAD"),
        **(context or {}),
    }
    return subprocess.run(
        ["bash", "scripts/ci.sh", "supply-chain"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("planted", [False, True])
def test_pull_request_scans_removed_content(
    history_tree: Path, tmp_path: Path, planted: bool
) -> None:
    head = _merge_branch(history_tree, planted=planted)
    result = _supply_chain(history_tree, tmp_path)
    assert (result.returncode != 0) == planted
    base = _git(history_tree, "rev-parse", "HEAD^1")
    assert f"2 pull request commits ({base}..{head})" in result.stdout
    assert FAKE_TOKEN not in result.stdout + result.stderr
    # The final directory is clean even when the branch's history is not.
    assert _scan(history_tree).returncode == 0


def test_pull_request_rejects_shallow_checkout(history_tree: Path, tmp_path: Path) -> None:
    _merge_branch(history_tree)
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--quiet", "--depth=2", history_tree.as_uri(), str(shallow)], check=True
    )
    result = _supply_chain(shallow, tmp_path)
    assert result.returncode != 0
    assert "requires a full checkout" in result.stderr


@pytest.mark.parametrize(
    "context",
    [
        {"GITHUB_SHA": ""},
        {"GITHUB_SHA": "0" * 40},
        {"GITHUB_REF": "refs/heads/main"},
        {"GITHUB_EVENT_NAME": ""},
        {"GITHUB_EVENT_NAME": "pull_request_target", "GITHUB_REF": "refs/heads/main"},
    ],
)
def test_pull_request_rejects_missing_context(
    history_tree: Path, tmp_path: Path, context: dict[str, str]
) -> None:
    _merge_branch(history_tree)
    assert _supply_chain(history_tree, tmp_path, context=context).returncode != 0


def test_pull_request_requires_merge_parents(history_tree: Path, tmp_path: Path) -> None:
    assert _supply_chain(history_tree, tmp_path).returncode != 0


def test_pull_request_rejects_empty_range(history_tree: Path, tmp_path: Path) -> None:
    merge = _git(
        history_tree, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-p", "HEAD^", "-m", "empty merge"
    )
    _git(history_tree, "checkout", "--quiet", merge)
    result = _supply_chain(history_tree, tmp_path)
    assert result.returncode != 0
    assert "no pull request commits" in result.stderr


def test_scanner_error_fails_stage(history_tree: Path, tmp_path: Path) -> None:
    _merge_branch(history_tree)
    assert _supply_chain(history_tree, tmp_path, scanner_error=True).returncode != 0


def test_unreadable_historical_blob_fails_stage(history_tree: Path, tmp_path: Path) -> None:
    _merge_branch(history_tree, planted=True)
    blob = _git(history_tree, "rev-parse", "feature^:temporary.py")
    # Only a disposable test object: commit ancestry and the final tree remain valid.
    (history_tree / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    result = _supply_chain(history_tree, tmp_path)
    assert result.returncode != 0
    assert "scanner diagnostics" in result.stdout


@pytest.mark.parametrize("planted", [False, True])
def test_nightly_scans_current_commit(history_tree: Path, tmp_path: Path, planted: bool) -> None:
    if planted:
        _plant(history_tree, "current.py")
        _commit(history_tree, "current change")
        # Directory alone cannot detect the now-removed committed content.
        (history_tree / "current.py").unlink()
    result = _supply_chain(
        history_tree,
        tmp_path,
        context={"GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main"},
    )
    assert (result.returncode != 0) == planted
    assert "current commit (non-pull-request run)" in result.stdout
