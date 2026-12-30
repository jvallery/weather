# SPDX-License-Identifier: MIT
"""The recovery pages name every database client and the limits that the drills enforce."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "deploy/k8s"
OPERATIONS = ROOT / "docs/operations"
LOGIN = re.compile(r"weather-pg-(migrator|ingest|worker|api|editor)")
MEDIA_DRILL = ROOT / "deploy/acceptance/restore/media-drill.yaml"


def objects():
    for path in sorted(K8S.rglob("*.yaml")):
        for item in yaml.safe_load_all(path.read_text()):
            if isinstance(item, dict) and "kind" in item:
                yield path, item


def section(page: str, heading: str) -> str:
    """The text from a heading that starts so to the next one of the same or a higher level."""
    text = (OPERATIONS / page).read_text()
    level = heading.split(" ")[0]
    start = text.index(f"\n{heading}")
    end = re.compile(rf"^#{{1,{len(level)}}} ", re.M).search(text, start + len(heading) + 1)
    return text[start : end.start() if end else None]


def database_clients(*kinds: str) -> set[str]:
    clients = set()
    for _, item in objects():
        if item["kind"] in kinds:
            spec = item["spec"]
            pod = spec.get("jobTemplate", {"spec": spec})["spec"]["template"]["spec"]
            if LOGIN.search(yaml.safe_dump(pod)):
                clients.add(item["metadata"]["name"])
    return clients


def test_recovery_names_every_workload_with_a_database_login():
    services = database_clients("Deployment", "StatefulSet")
    jobs = database_clients("Job", "CronJob")
    # The search itself must find what it is for.
    assert {"api", "media-maintenance", "pipeline-skycam-east", "tempest-receiver"} <= services
    assert {"weather-migrate", "weather-pg-restore-drill"} <= jobs
    for heading, clients in (
        ("### 1. Preserve", services),
        ("#### Binding inventory", services | jobs),
        ("### 6. Cut over", services),
    ):
        named = set(re.findall(r"`([a-z0-9-]+)`", section("recovery.md", heading)))
        assert clients <= named, f"{heading}: {sorted(clients - named)}"


def test_recovery_names_every_policy_that_selects_the_database():
    inventory = section("recovery.md", "#### Binding inventory")
    paths = {
        path.relative_to(K8S).as_posix()
        for path, item in objects()
        if item["kind"] == "NetworkPolicy"
        and re.search(r"cnpg\.io/cluster: weather-pg$", yaml.safe_dump(item["spec"]), re.M)
    }
    assert "media-maintenance/network-policy.yaml" in paths
    assert not [path for path in sorted(paths) if path not in inventory]


def test_drills_policy_and_pages_have_the_same_limits():
    policy = yaml.safe_load((K8S / "database/recovery-policy.yaml").read_text())["data"]
    drills = [K8S / "restore-drill/cronjob.yaml", MEDIA_DRILL]
    for kind in ("rpo", "rto"):
        hours = int(policy[f"recovery.drill_{kind}_target_hours"])
        assert hours == 24
        for path in drills:
            (cronjob,) = (
                item
                for item in yaml.safe_load_all(path.read_text())
                if item and item["kind"] == "CronJob"
            )
            pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            values = [
                e["value"]
                for c in pod["containers"]
                for e in c["env"]
                if e["name"] == f"MAX_{kind.upper()}_SECONDS"
            ]
            assert values == [str(hours * 3600)], path.name
    for page in ("recovery.md", "database.md"):
        text = (OPERATIONS / page).read_text()
        assert "recovery.drill_rpo_target_hours" in text
        assert "recovery.drill_rto_target_hours" in text
        assert re.search(r"at\s+most\s+(\*\*)?24 h", text)


def test_collector_step_after_a_reverted_release():
    assert "capture.md#collectors-after-a-reverted-release" in section(
        "deploy.md", "## Rollback and recovery"
    )
    step = section("capture.md", "## Collectors after a reverted release")
    for part in ("delete pod", "updateRevision", "weather_capture_last_good_frame_age_seconds"):
        assert part in step


def test_the_role_login_job_is_collected():
    job = yaml.safe_load((ROOT / "deploy/acceptance/restore/role-logins.yaml").read_text())
    assert 0 < job["spec"]["ttlSecondsAfterFinished"] <= 86400
