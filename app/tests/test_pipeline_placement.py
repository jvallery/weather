# SPDX-License-Identifier: MIT
"""Keep the camera pipelines on at least two nodes, on every release."""

from pathlib import Path
from typing import Any

import yaml

MANIFEST = Path(__file__).resolve().parents[2] / "deploy/k8s/pipeline/deployments.yaml"
FIRST = "pipeline-skycam-west"
UNITS = {"Mi": 1, "Gi": 1024}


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


def memory_request(deployment: dict[str, Any]) -> int:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    quantity = containers[0]["resources"]["requests"]["memory"]
    return int(quantity[:-2]) * UNITS[quantity[-2:]]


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


def test_the_smallest_pipeline_finds_its_place_first() -> None:
    # While the other two still share a node, the first to restart has to find room elsewhere.
    deployments = pipelines()
    first = deployments.pop(FIRST)
    for deployment in deployments.values():
        assert wave(first) < wave(deployment)
        assert memory_request(first) <= memory_request(deployment)
        assert deployment["spec"]["strategy"]["type"] == "Recreate"
