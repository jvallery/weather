# SPDX-License-Identifier: MIT
"""Keep endpoint withdrawal and probe tolerance intact across manifest edits."""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2] / "deploy/k8s"


def deployment(path: str, name: str) -> dict[str, Any]:
    return next(
        doc
        for doc in yaml.safe_load_all((ROOT / path).read_text())
        if doc and doc["kind"] == "Deployment" and doc["metadata"]["name"] == name
    )


def test_api_pauses_before_signalling_and_keeps_a_media_drain_budget() -> None:
    pod = deployment("application.yaml", "api")["spec"]["template"]["spec"]
    api = next(container for container in pod["containers"] if container["name"] == "api")
    pause = api["lifecycle"]["preStop"]["sleep"]["seconds"]
    assert pause == 10
    # The pause consumes grace too. Preserve 110 s for streams and listener cleanup:
    # an illustrative 30 s upstream wait plus a 60 s blocked write fits with margin.
    # Per-operation timeouts do not bound a whole transfer or server shutdown.
    assert pod["terminationGracePeriodSeconds"] - pause >= 110


@pytest.mark.parametrize(
    ("path", "name", "ready_path", "live_path"),
    [
        ("preview/preview.yaml", "weather-preview", "/healthz", "/healthz"),
        ("receiver/receiver.yaml", "tempest-receiver", "/ready", "/live"),
    ],
)
def test_serving_probes_tolerate_short_stalls(
    path: str, name: str, ready_path: str, live_path: str,
) -> None:
    pod = deployment(path, name)["spec"]["template"]["spec"]
    container = pod["containers"][0]
    for probe, endpoint, timeout, period in (
        ("readinessProbe", ready_path, 3, 10),
        ("livenessProbe", live_path, 5, 20),
    ):
        assert container[probe]["httpGet"]["path"] == endpoint
        assert container[probe]["timeoutSeconds"] == timeout
        assert container[probe]["periodSeconds"] == period


def test_public_preview_uses_the_production_priority() -> None:
    pod = deployment("preview/preview.yaml", "weather-preview")["spec"]["template"]["spec"]
    assert pod["priorityClassName"] == "estate-production"
