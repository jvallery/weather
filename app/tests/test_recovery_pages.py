# SPDX-License-Identifier: MIT
"""The recovery pages agree with the manifests: database clients, cleanup flags, drill limits and
the image of the migration hook."""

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
        ("### 1. Stop", services),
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


def cleanup_flags() -> dict[str, set[str]]:
    """The switches that let a process delete staged files or stored objects, by workload."""
    switch = re.compile(r"WEATHER_\w*(CLEANUP|GC|RETENTION|DELETION)\w*_ENABLED")
    flags: dict[str, set[str]] = {}
    for _, item in objects():
        if item["kind"] != "Deployment":
            continue
        for container in item["spec"]["template"]["spec"]["containers"]:
            for entry in container.get("env", []):
                if switch.fullmatch(entry["name"]) and entry.get("value") == "true":
                    flags.setdefault(item["metadata"]["name"], set()).add(entry["name"])
    return flags


def recovery_fault(component: dict, used: set[str], *, active: bool) -> str | None:
    """The stop as Git holds it. While a recovery runs, writers come back one by one and cleanup is
    turned on by value: a flag that is missing would fall back to the pipelines' own "true"."""
    writers = database_clients("Deployment", "StatefulSet") - {"weather-preview"}
    stopped = {r["name"] for r in component.get("replicas", []) if r["count"] == 0}
    pipelines = {"kind": "Deployment", "labelSelector": "app.kubernetes.io/component=pipeline"}
    values: dict[str, str] = {}
    for entry in component.get("patches", []):
        if entry["target"] == pipelines:
            (container,) = yaml.safe_load(entry["patch"])["spec"]["template"]["spec"]["containers"]
            values = {e["name"]: e["value"] for e in container.get("env") or []}
    if set(values) != used or not set(values.values()) <= {"true", "false"}:
        return "a cleanup flag is not set"
    if values["WEATHER_CLEANUP_STALE_ENABLED"] == "true" != values["WEATHER_CLEANUP_ENABLED"]:
        return "the stale sweep comes last"
    if active:
        return None
    return None if stopped == writers and set(values.values()) == {"false"} else "not the full stop"


def test_a_recovery_under_way_cannot_lose_its_cleanup_flags():
    used = set().union(*cleanup_flags().values())
    text = (ROOT / "deploy/recovery/kustomization.yaml").read_text()
    full = yaml.safe_load(text)
    full["patches"][0]["patch"] = re.sub("'true'", "'false'", full["patches"][0]["patch"])
    started = {**full, "replicas": full["replicas"][:-1]}
    assert recovery_fault(started, used, active=True) is None
    assert recovery_fault(started, used, active=False) == "not the full stop"
    assert "not set" in recovery_fault({**full, "patches": full["patches"][1:]}, used, active=True)

    def changed(old: str, new: str) -> dict:
        target, patch = full["patches"][0]["target"], full["patches"][0]["patch"]
        assert old in patch
        return {**full, "patches": [{"target": target, "patch": patch.replace(old, new)}]}

    ordinary = "WEATHER_CLEANUP_ENABLED\n          value: '{}'"
    stale = "WEATHER_CLEANUP_STALE_ENABLED\n          value: '{}'"
    on = changed(ordinary.format("false"), ordinary.format("true"))
    assert recovery_fault(on, used, active=True) is None
    early = changed(stale.format("false"), stale.format("true"))
    assert "comes last" in recovery_fault(early, used, active=True)
    gone = changed(f"\n        - name: {stale.format('false')}", "")
    assert "not set" in recovery_fault(gone, used, active=True)


def test_recovery_turns_off_every_cleanup_flag_before_a_pipeline_starts():
    flags = cleanup_flags()
    assert set(flags) == {"pipeline-skycam-east", "pipeline-skycam-west", "pipeline-frontyard-1"}
    used = set().union(*flags.values())
    assert {"WEATHER_CLEANUP_ENABLED", "WEATHER_CLEANUP_STALE_ENABLED"} <= used
    stop = section("recovery.md", "### 1. Stop")
    commands = re.search(r"```sh\n(.*?)```", stop, re.S)[1]
    for name in used:
        assert f"{name}=false" in commands
    for workload in flags:
        assert f"deployment/{workload}" in commands
    root = yaml.safe_load((K8S / "kustomization.yaml").read_text())
    component = yaml.safe_load((ROOT / "deploy/recovery/kustomization.yaml").read_text())
    active = "../recovery" in root["components"]
    assert recovery_fault(component, used, active=active) is None
    assert "- ../recovery" in stop
    resume = section("recovery.md", "### 6. Cut over")
    settled = section("recovery.md", "### 7. Turn cleanup on again")
    for name in used:
        assert name in resume[: resume.index("Resume `tempest-receiver`")]
        assert name in settled


def test_recovery_stops_the_writers_before_it_needs_git_or_the_database():
    stop = section("recovery.md", "### 1. Stop")
    writers = database_clients("Deployment", "StatefulSet") - {"weather-preview"}
    first = stop.index("```sh")
    commands = stop[first : stop.index("```", first + 5)]
    hold, scale = commands.index("skip-reconcile=true"), commands.index("--replicas=0")
    # Self-heal would start them again, so it is held first.
    assert hold < scale
    assert not [w for w in sorted(writers) if f"deployment/{w}" not in commands]
    cronjobs = {i["metadata"]["name"] for _, i in objects() if i["kind"] == "CronJob"}
    assert not [c for c in sorted(cronjobs) if c not in commands]
    assert "git " not in commands and "psql" not in commands


PIN = re.compile(r"- name: weather-app\n  newName: (\S+)\n  digest: (sha256:[0-9a-f]{64})\n")
HELD = re.compile(r"(\S+)@(sha256:[0-9a-f]{64})")
ROLLED_BACK = "weather.vallery.net/rolled-back-to"


def hook_fault(kustomization: str, migrate: str) -> str | None:
    """deploy.md, "Roll back across a migration": the hook runs the release's own image, except
    while the application is held at the older image that the hook's annotation names."""
    name, digest = PIN.search(kustomization).groups()
    job = next(i for i in yaml.safe_load_all(migrate) if i["kind"] == "Job")
    image = job["spec"]["template"]["spec"]["containers"][0]["image"]
    older = job["metadata"]["annotations"].get(ROLLED_BACK)
    if image == "weather-app":
        return None if older is None else "the annotation is left over"
    held = HELD.fullmatch(image)
    if not held or held[1] != name or held[2] == digest:
        return "the hook's image is no newer release of weather-app"
    return None if older == digest else "the release moved on: give the hook its own image back"


def test_the_migration_hook_follows_the_release_unless_it_is_rolled_back():
    kustomization = (K8S / "kustomization.yaml").read_text()
    migrate = (K8S / "migrate/migrate.yaml").read_text()
    assert hook_fault(kustomization, migrate) is None

    name, digest = PIN.search(kustomization).groups()
    older, next_one = ("sha256:" + c * 64 for c in "ab")
    normal = re.sub(rf"\n    {ROLLED_BACK}: .*", "", migrate)
    normal = re.sub(r"image: \S+", "image: weather-app", normal)
    held = normal.replace("image: weather-app", f"image: {name}@{digest}").replace(
        "  annotations:\n", f"  annotations:\n    {ROLLED_BACK}: {older}\n", 1
    )
    at = {d: kustomization.replace(digest, d) for d in (older, next_one)}
    assert hook_fault(at[older], held) is None
    # The next release would run without its migration.
    assert "moved on" in hook_fault(at[next_one], held)
    assert "moved on" in hook_fault(at[older], held.replace(older, next_one))
    assert "left over" in hook_fault(kustomization, held.replace(f"{name}@{digest}", "weather-app"))
    assert "no newer" in hook_fault(kustomization, held)
    page = section("deploy.md", "### Roll back across a migration")
    assert ROLLED_BACK in page and "migrate/migrate.yaml" in page
