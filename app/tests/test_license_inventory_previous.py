# SPDX-License-Identifier: MIT
"""--update sets the previous web image for a web update only, also before the bot commits."""

import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OLD, LIVE, NEXT = (f"registry.example/web@sha256:{digit * 64}" for digit in "123")


def git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True)


def deploy(repo: Path, image: str) -> None:
    name, digest = image.split("@")
    (repo / "deploy/k8s/kustomization.yaml").write_text(
        f"images:\n- name: weather-web\n  newName: {name}\n  digest: {digest}\n"
    )


def commit(repo: Path) -> None:
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--message", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone on main: the deployed web image is newer than the one that Dockerfile.web names."""
    for path in ("ci/check-previous.py", "ci/images.tsv", "scripts/license_inventory.py"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    for path in ("web", "deploy/k8s"):
        (tmp_path / path).mkdir(parents=True)
    (tmp_path / "web/pnpm-lock.yaml").write_text("old\n")
    (tmp_path / "uv.lock").write_text("old\n")
    (tmp_path / "Dockerfile.web").write_text(f"FROM {OLD} AS previous\nFROM base AS build\n")
    deploy(tmp_path, LIVE)
    git(tmp_path, "init", "--quiet", "--initial-branch=main")
    commit(tmp_path)
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    return tmp_path


def previous(repo: Path) -> str:
    runpy.run_path(str(repo / "scripts/license_inventory.py"))["renew_previous"]()
    first, rest = (repo / "Dockerfile.web").read_text().split("\n", 1)
    assert rest == "FROM base AS build\n"
    return first.removeprefix("FROM ").removesuffix(" AS previous")


def check(repo: Path) -> None:
    runpy.run_path(str(repo / "ci/check-previous.py"))["check"]()


def test_uncommitted_web_update_gets_the_live_image_and_passes_the_check(repo: Path) -> None:
    (repo / "web/pnpm-lock.yaml").write_text("new\n")
    assert previous(repo) == LIVE
    commit(repo)
    check(repo)


def test_python_only_update_leaves_the_dockerfile_alone(repo: Path) -> None:
    (repo / "uv.lock").write_text("new\n")
    assert previous(repo) == OLD
    commit(repo)
    check(repo)


def test_committed_web_change_gets_the_image_that_main_deploys_now(repo: Path) -> None:
    git(repo, "switch", "--quiet", "--create", "topic")
    (repo / "web/pnpm-lock.yaml").write_text("new\n")
    commit(repo)
    with pytest.raises(SystemExit, match="base web pin"):
        check(repo)
    git(repo, "switch", "--quiet", "main")
    deploy(repo, NEXT)
    commit(repo)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "--quiet", "topic")
    assert previous(repo) == NEXT
