# SPDX-License-Identifier: MIT
"""Keep the camera pipelines on at least two nodes, on every release."""

import re
from pathlib import Path
from typing import Any

import yaml

MANIFEST = Path(__file__).resolve().parents[2] / "deploy/k8s/pipeline/deployments.yaml"


def pipelines() -> dict[str, dict[str, Any]]:
    found = {
        doc["metadata"]["name"]: doc
        for doc in yaml.safe_load_all(MANIFEST.read_text())
        if doc and doc["kind"] == "Deployment"
    }
    assert len(found) == 3
    return found


def wave(deployment: dict[str, Any]) -> int:
    return int(deployment["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"])


def test_at_most_two_pipelines_share_a_node() -> None:
    deployments = pipelines()
    for name, deployment in deployments.items():
        hard = [
            rule
            for rule in deployment["spec"]["template"]["spec"].get("topologySpreadConstraints", [])
            if rule["whenUnsatisfiable"] == "DoNotSchedule"
        ]
        assert len(hard) == 1, name
        assert hard[0]["topologyKey"] == "kubernetes.io/hostname"
        # Tainted nodes count as empty domains, so the lowest count is 0 and maxSkew is the cap.
        assert hard[0]["nodeTaintsPolicy"] == "Ignore"
        assert hard[0]["maxSkew"] == 2
        # The rule only works when it counts all three pipelines.
        selected = hard[0]["labelSelector"]["matchLabels"].items()
        for other in deployments.values():
            assert selected <= other["spec"]["template"]["metadata"]["labels"].items()


def test_no_pipeline_waits_in_an_earlier_sync_wave() -> None:
    # Argo CD gates every wave but the last on health: a Pending pipeline would hold a revert.
    waves = [
        int(match)
        for path in MANIFEST.parents[1].rglob("*.yaml")
        for match in re.findall(r"argocd\.argoproj\.io/sync-wave: '(-?\d+)'", path.read_text())
    ]
    assert {wave(deployment) for deployment in pipelines().values()} == {max(waves)}
