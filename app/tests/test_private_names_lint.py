# SPDX-License-Identifier: MIT
"""scripts/lint_private_names.py finds each shape of private name and never prints the name.

All names here are invented, and joined at runtime so that the lint does not find this file.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/lint_private_names.py"
spec = importlib.util.spec_from_file_location("lint_private_names", SCRIPT)
assert spec and spec.loader
lint = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = lint
spec.loader.exec_module(lint)


def j(*parts: str) -> str:
    return "".join(parts)


PRIVATE = [
    ("docs/a.md", "numbered node", j("runs on no", "de42")),
    ("deploy/k8s/a.yaml", "numbered node", j("values: [vm-exam", "ple-host42]")),
    (
        "deploy/k8s/a.yaml",
        "node chosen by its name; use a label",
        j("- key: kubernetes.io", "/hostname"),
    ),
    ("deploy/k8s/a.yaml", "node chosen by its name; use a label", j("  node", "Name: quartz")),
    ("docs/a.md", "numbered VLAN", j("listens on VLA", "N 4042")),
    ("docs/a.md", "host network interface", j("a child of en", "p99s9")),
    ("app/a.py", "private address", j("HOST = '10.", "99.98.97'")),
    ("deploy/k8s/a.yaml", "private address", j("cidr: 192.", "168.250.0/24")),
    ("app/a.py", "hardware address", j("02:00:00", ":00:00:01")),
    ("docs/a.md", "private repository", j("see jvall", "ery/example-private")),
    ("docs/a.md", "private repository", j("https://github.com/jvall", "ery/weatherproof")),
    ("deploy/k8s/a.yaml", "place of the secret bundle", j("# from secr", "ets/example")),
    ("scripts/a.sh", "another project's database", j("exec example-d", "b-0")),
    ("scripts/a.sh", "another project's namespace", j("-n example-pr", "od get")),
    ("docs/a.md", "recovery copy", j("bucket `example-cus", "tody-store`")),
    ("docs/a.md", "recovery copy", j("`s3:", "//example/path`")),
    ("docs/a.md", "storage class", j("on `longh", "orn-example`")),
    ("docs/a.md", "name of the storage server", j("the Quartz ", "staging share")),
    ("docs/a.md", "hosts of a placement", j("placed them ", "on quartz and basalt")),
    ("docs/a.md", "town of the station", j("Current weather ", "in Exampleton")),
]
PUBLIC = [
    ("docs/a.md", "`s3://<custody-bucket>/<database-custody-prefix><archive-prefix>`"),
    (
        "docs/a.md",
        "on `<receiver-node-a>`, VLAN `<receiver-vlan-id>`; the NFS mount; Static NFS claims",
    ),
    ("docs/a.md", "https://github.com/jvallery/weather and jvallery/weather-app"),
    ("deploy/k8s/a.yaml", "except: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16]"),
    ("deploy/k8s/a.yaml", "- key: weather.vallery.net/receiver-ready"),
    ("deploy/k8s/a.yaml", "topologyKey: kubernetes.io/hostname"),
    ("deploy/k8s/a.yaml", "image: registry.vallery.net/jvallery/garage-runtime-deadline"),
    ("deploy/k8s/a.yaml", "exec weather-pg-1; mountPath: /run/secrets/camera"),
    # A manifest has to name what it uses.
    ("deploy/k8s/a.yaml", "destinationPath: s3://weather-example/base"),
]


@pytest.mark.parametrize(("path", "name", "text"), PRIVATE)
def test_private_name_is_found(path: str, name: str, text: str) -> None:
    assert (2, name) in list(lint.findings(path, f"first line\n{text}\n"))


@pytest.mark.parametrize(("path", "text"), PUBLIC)
def test_public_text_passes(path: str, text: str) -> None:
    assert list(lint.findings(path, text)) == []


def test_every_rule_has_an_example() -> None:
    assert {name for _, name, _ in PRIVATE} == {rule.name for rule in lint.RULES}


def test_attachment_is_named_in_its_annotation_only() -> None:
    line = j("        k8s.v1.cni.cncf.io/networks: weather/example-vla", "n42")
    assert list(lint.findings("deploy/k8s/a.yaml", line)) == []
    assert list(lint.findings("deploy/k8s/a.yaml", f"# {line}"))
    assert list(lint.findings("docs/a.md", line))


def test_run_fails_without_printing_the_name(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / SCRIPT.name
    script.write_text(SCRIPT.read_text())

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script)], capture_output=True, text=True, check=False
        )

    assert run().returncode == 0
    planted = j("no", "de42")
    (tmp_path / "planted.md").write_text(f"It runs on {planted}.\n")
    result = run()
    assert result.returncode == 1
    assert "planted.md:1: numbered node" in result.stdout
    assert planted not in result.stdout + result.stderr
