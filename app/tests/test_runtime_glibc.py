# SPDX-License-Identifier: MIT
"""Exercise the application and web runtime checks against a disposable dpkg database."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(params=["Dockerfile.app", "Dockerfile.web"])
def runtime(request: pytest.FixtureRequest) -> str:
    dockerfile = ROOT / request.param
    return dockerfile.read_text().rsplit("\nFROM ", 1)[1].replace("\\\n", " ")


def test_upgrade_installed_glibc_only(runtime: str) -> None:
    install = next(line for line in runtime.splitlines() if "apt-get install" in line)
    assert {"--only-upgrade", "libc6", "libc-bin"} <= set(install.split())


@pytest.mark.parametrize("package", ["libc6", "libc-bin"])
@pytest.mark.parametrize(
    ("version", "accepted"),
    [
        (None, False),
        ("2.41-12+deb13u5", False),
        ("2.41-12+deb13u6", True),
        ("2.41-12+deb13u10", True),
    ],
)
def test_runtime_glibc_floor(
    runtime: str, tmp_path: Path, package: str, version: str | None, accepted: bool
) -> None:
    if not (shutil.which("dpkg-query") and shutil.which("dpkg")):
        if os.environ.get("WEATHER_CI_IN_CLUSTER") == "1":
            pytest.fail("Debian package tools are required in CI")
        pytest.skip("Requires Debian package tools")

    versions: dict[str, str | None] = dict.fromkeys(("libc6", "libc-bin"), "2.41-12+deb13u6")
    versions[package] = version
    (tmp_path / "status").write_text(
        "".join(
            f"Package: {name}\nStatus: install ok installed\nArchitecture: all\n"
            f"Version: {value}\nMaintainer: Test <test@example.org>\nDescription: Fixture\n\n"
            for name, value in versions.items()
            if value is not None
        )
    )
    guard = next(line for line in runtime.splitlines() if line.startswith("RUN for pkg in libc6"))
    result = subprocess.run(
        ["/bin/sh", "-c", guard.removeprefix("RUN ")],
        env={**os.environ, "DPKG_ADMINDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == accepted, result.stderr
