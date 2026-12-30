# SPDX-License-Identifier: MIT
"""weather#77 media drill manifest invariants and verdict; no cluster is contacted."""

import importlib.util
import re
import sys
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RESTORE = ROOT / "deploy/acceptance/restore"
LABEL = "weather.vallery.net/restore-drill"
RETIRED = re.compile(r"weather-db-vallery|weather-pg-backup-b2-reader|weather-pg-b2")


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # No __pycache__ next to the drill scripts (the ConfigMap generator lists that directory).
    sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


def scripts() -> list[Path]:
    return sorted(p for p in (RESTORE / "media-drill").iterdir() if p.suffix in {".sh", ".py"})


driver = load("media_drill_driver", RESTORE / "media-drill/driver.py")
helper = load("media_drill_helper", ROOT / "scripts/media_restore_drill.py")


def manifests():
    policy, cronjob = yaml.safe_load_all((RESTORE / "media-drill.yaml").read_text())
    return policy, cronjob, cronjob["spec"]["jobTemplate"]["spec"]


class MediaDrillManifestTests(unittest.TestCase):
    def test_weekly_cronjob_with_one_attempt_and_ttl(self):
        _, cronjob, job = manifests()
        self.assertEqual(cronjob["kind"], "CronJob")
        self.assertEqual(cronjob["metadata"]["name"], helper.CRONJOB)
        spec = cronjob["spec"]
        self.assertIs(spec["suspend"], False)
        self.assertEqual(spec["concurrencyPolicy"], "Forbid")
        minute, hour, dom, month, dow = spec["schedule"].split()
        self.assertEqual((dom, month), ("*", "*"))
        self.assertRegex(dow, r"^[0-6]$")
        # A Job, never a bare Pod (weather#328): one attempt, a deadline and a TTL.
        self.assertEqual(job["backoffLimit"], 0)
        self.assertEqual(job["activeDeadlineSeconds"], 10800)
        self.assertEqual(job["ttlSecondsAfterFinished"], 3600)

    def test_driver_is_the_only_main_container(self):
        _, _, job = manifests()
        pod = job["template"]["spec"]
        self.assertEqual([c["name"] for c in pod["containers"]], ["driver"])
        inits = {c["name"]: c.get("restartPolicy") for c in pod["initContainers"]}
        # Run-to-completion steps first; long-running helpers are native sidecars, so the pod
        # ends with the driver's exit code.
        self.assertEqual(
            inits,
            {
                "policy-ready": None,
                "keys": None,
                "catalog-init": None,
                "catalog": "Always",
                "garage": "Always",
                "api": "Always",
                "web": "Always",
            },
        )
        self.assertEqual(list(inits)[:3], ["policy-ready", "keys", "catalog-init"])

    def test_policy_selects_only_drill_pods_and_allows_dns_and_public_https(self):
        policy, _, job = manifests()
        labels = job["template"]["metadata"]["labels"]
        selector = policy["spec"]["podSelector"]["matchLabels"]
        self.assertEqual(selector[LABEL], "media")
        self.assertTrue(all(labels.get(k) == v for k, v in selector.items()))
        self.assertEqual(policy["spec"]["policyTypes"], ["Ingress", "Egress"])
        self.assertNotIn("ingress", policy["spec"])
        dns, https = policy["spec"]["egress"]
        self.assertEqual({p["port"] for p in dns["ports"]}, {53})
        self.assertEqual([p["port"] for p in https["ports"]], [443])
        block = https["to"][0]["ipBlock"]
        self.assertEqual(block["cidr"], "0.0.0.0/0")
        self.assertTrue({"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"} <= set(block["except"]))
        # Only pods carry the drill label; the standing objects do not.
        for obj in (policy, manifests()[1]):
            self.assertNotIn(LABEL, obj["metadata"]["labels"])

    def test_pod_isolation(self):
        _, _, job = manifests()
        spec = job["template"]["spec"]
        self.assertFalse(spec["automountServiceAccountToken"])
        self.assertFalse(spec["enableServiceLinks"])
        self.assertNotIn("serviceAccountName", spec)
        self.assertEqual(spec["restartPolicy"], "Never")
        self.assertTrue(spec["securityContext"]["runAsNonRoot"])
        # The app's fixed database name resolves to the pod's own catalog copy.
        self.assertEqual(spec["hostAliases"], [{"ip": "127.0.0.1", "hostnames": ["weather-pg-rw"]}])

    def test_custody_reader_by_name_only_and_api_never_holds_originals(self):
        _, _, job = manifests()
        pod = job["template"]["spec"]
        containers = pod["initContainers"] + pod["containers"]
        secrets = {
            (c["name"], e["valueFrom"]["secretKeyRef"]["name"])
            for c in containers
            for e in c.get("env", [])
            if "secretKeyRef" in e.get("valueFrom", {})
        }
        self.assertEqual(
            secrets,
            {
                ("catalog-init", "weather-custody-restore-reader"),
                ("driver", "weather-custody-restore-reader"),
            },
        )
        self.assertFalse(any(v.get("secret") for v in pod["volumes"]))
        api = next(c for c in containers if c["name"] == "api")
        mounts = {m["mountPath"]: m.get("subPath") for m in api["volumeMounts"]}
        self.assertEqual(mounts["/var/run/weather-garage/weather-media"], "garage/weather-media")
        self.assertFalse(any("originals" in (m.get("subPath") or "") for m in api["volumeMounts"]))
        for c in containers:
            # Pinned by digest, or the app images the deploy/k8s images: transformer pins.
            image = c["image"]
            self.assertTrue("@sha256:" in image or image in {"weather-app", "weather-web"})
            self.assertFalse(c["securityContext"]["allowPrivilegeEscalation"])
            self.assertTrue(c["securityContext"]["readOnlyRootFilesystem"])

    def test_catalog_restores_from_the_weather_pg_drill_source(self):
        init = (RESTORE / "media-drill/catalog-init.sh").read_text()
        store = yaml.safe_load((ROOT / "deploy/k8s/restore-drill/drill.yaml").read_text())["spec"][
            "configuration"
        ]["destinationPath"]
        self.assertIn(f"src={store};", init)
        for path in [RESTORE / "media-drill.yaml", *scripts()]:
            with self.subTest(path=path.name):
                self.assertIsNone(RETIRED.search(path.read_text()))

    def test_generator_lists_every_script_and_deploy_includes_it(self):
        kustomization = yaml.safe_load((RESTORE / "kustomization.yaml").read_text())
        (generator,) = kustomization["configMapGenerator"]
        self.assertEqual(generator["name"], helper.CRONJOB)
        self.assertEqual(
            sorted(Path(f).name for f in generator["files"]),
            [p.name for p in scripts()],
        )
        self.assertNotIn(LABEL, generator["options"]["labels"])
        parent = yaml.safe_load((ROOT / "deploy/k8s/restore-drill/kustomization.yaml").read_text())
        self.assertIn("../../acceptance/restore", parent["resources"])


GOOD_PROBES = {
    "day_page_status": 200,
    "day_page_has_media": True,
    "day_page_mentions_unavailable": True,
    "media_restored_still_status": 200,
    "media_deleted_status": 404,
    "media_original_status": 404,
}


class MediaDrillVerdictTests(unittest.TestCase):
    def verdict(self, **changes):
        args = {
            "tally": {
                "weather-media": {"catalog_rows": 3, "copied": 3},
                "weather-originals": {"catalog_rows": 1, "copied": 1},
            },
            "mismatches": [],
            "custody_missing": [],
            "deleted": object(),
            "exact": True,
            "reconcile": {"weather-media": {"rc": 0}, "weather-originals": {"rc": 0}},
            "rpo_ok": True,
            "targets_met": True,
            "probes": GOOD_PROBES,
        }
        return driver.verdict(**{**args, **changes})

    def test_pass_needs_full_copy_exact_negative_test_and_probes(self):
        self.assertTrue(self.verdict())
        for changes in (
            {"tally": {"weather-media": {"catalog_rows": 3, "copied": 2}}},
            {
                "tally": {
                    "weather-media": {"catalog_rows": 3, "copied": 2},
                    "weather-originals": {"catalog_rows": 1, "copied": 1},
                }
            },
            {"mismatches": ["k"]},
            {"custody_missing": ["id"]},
            {"deleted": None},
            {"exact": False},
            {"reconcile": {"weather-media": {"rc": 3}, "weather-originals": {"rc": 0}}},
            {"rpo_ok": False},
            {"targets_met": False},
            {"probes": {**GOOD_PROBES, "day_page_mentions_unavailable": False}},
            {"probes": {**GOOD_PROBES, "media_deleted_status": 200}},
            {"probes": {**GOOD_PROBES, "media_original_status": 200}},
            {"probes": {**GOOD_PROBES, "media_restored_still_status": 503}},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(self.verdict(**changes))

    def test_rpo_403_is_absent_only_above_the_newest_present_key(self):
        cands = [
            {
                "bucket": bucket,
                "object_key": f"{bucket}-{i}",
                "created_epoch": 1000 - i,
                "next_created_epoch": 1001 - i if i else None,
            }
            for i in range(4)
            for bucket in driver.BUCKETS
        ]

        def read(media: list, originals: list, control=(True,)):
            states = [s for pair in zip(media, originals, strict=True) for s in pair]
            return driver.rpo_read(cands, states, 2000, 1500, *control)

        held = ["present"] * 4
        rpo, failures = read(["403", "present", "present", "404"], held)
        self.assertEqual(failures, [])
        # The oldest object missing for certain counts, also below the newest present one.
        self.assertEqual(rpo["achieved_rpo_seconds"], 1003)
        media = rpo["buckets"]["weather-media"]
        self.assertEqual(media["newer_catalog_objects_not_yet_in_custody"], 1)
        self.assertEqual(media["newer_absent_by_status"], {"403": 1})
        # One bucket copied a later hour than the other: no gap in either.
        rpo, failures = read(["403", "403", "403", "present"], held)
        self.assertEqual(failures, [])
        self.assertEqual(rpo["achieved_rpo_seconds"], 1002)
        # A gap below the newest copied key of the same bucket is one, in either bucket.
        _, failures = read(["present", "403", "present", "present"], held)
        self.assertEqual(
            failures, ["weather-media: 403 on 1 expected-present key(s): weather-media-1"]
        )
        _, failures = read(held, ["403", "present", "403", "403"])
        self.assertEqual(len(failures), 1)
        self.assertIn("weather-originals: 403 on 2 expected-present key(s)", failures[0])
        # A bucket custody does not hold at all fails, whatever the other holds.
        rpo, failures = read(held, ["403"] * 4)
        self.assertEqual(len(failures), 1)
        self.assertIn("weather-originals: no RPO candidate present", failures[0])
        self.assertIsNone(rpo["achieved_rpo_seconds"])
        _, failures = read(held, held, (False, "HEAD failed (403)"))
        self.assertEqual(failures, ["HEAD failed (403)"])

    def test_quiet_bucket_is_not_late_and_a_missing_object_is_dated_by_its_own_age(self):
        day, now = 86400, 10 * 86400
        # Nothing was recorded for 30 h, then one object an hour ago.
        cands = [
            {
                "bucket": bucket,
                "object_key": f"{bucket}-{created}",
                "created_epoch": created,
                "next_created_epoch": following,
            }
            for bucket in driver.BUCKETS
            for created, following in ((now - 3600, None), (now - 30 * 3600, now - 3600))
        ]

        def read(states, replay):
            return driver.rpo_read(cands, states, now, replay, True)

        # The new object is not copied yet: it is an hour late, not thirty.
        rpo, failures = read(["403", "present"] * 2, now - 60)
        self.assertEqual((failures, rpo["achieved_rpo_seconds"]), ([], 3600))
        self.assertIs(driver.rpo_within(rpo, failures, day), True)
        # Custody holds everything and the bucket is quiet: the catalog's own point counts.
        quiet = [c for c in cands if c["next_created_epoch"]]
        rpo, failures = driver.rpo_read(quiet, ["present"] * 2, now, now - 60, True)
        self.assertEqual((failures, rpo["achieved_rpo_seconds"]), ([], 60))
        # An old catalog cannot vouch for what came after it.
        rpo, failures = driver.rpo_read(quiet, ["present"] * 2, now, now - day - 1, True)
        self.assertEqual(failures, [])
        self.assertIs(driver.rpo_within(rpo, failures, day), False)
        rpo, failures = driver.rpo_read(quiet, ["present"] * 2, now, 0, True)
        self.assertEqual(len(failures), 2)
        self.assertIs(driver.rpo_within(rpo, failures, day), None)

    def test_rows_of_one_transaction_can_come_in_either_order(self):
        now = 10 * 86400
        for order in (0, 1):
            with self.subTest(order=order):
                cands, states = [], []
                for bucket in driver.BUCKETS:
                    pair = [("held", "present"), ("late", "403")]
                    for (key, state), following in zip(
                        pair[::-1] if order else pair, (None, now - 7200), strict=True
                    ):
                        cands.append(
                            {
                                "bucket": bucket,
                                "object_key": key,
                                "created_epoch": now - 7200,
                                "next_created_epoch": following,
                            }
                        )
                        states.append(state)
                rpo, failures = driver.rpo_read(cands, states, now, now - 60, True)
                self.assertEqual((failures, rpo["achieved_rpo_seconds"]), ([], 7200))

    def test_too_old_and_unreadable_are_different_answers(self):
        def rpo(*ages):
            return {"buckets": {str(i): {"achieved_rpo_seconds": a} for i, a in enumerate(ages)}}

        self.assertIs(driver.rpo_within(rpo(86400, 5), [], 86400), True)
        self.assertIs(driver.rpo_within(rpo(5, 86401), [], 86400), False)
        self.assertIsNone(driver.rpo_within(rpo(5), ["unreadable"], 86400))
        self.assertIs(driver.rpo_within(rpo(86401), ["unreadable"], 86400), False)

    def test_helper_job_names(self):
        self.assertEqual(helper.job_name("proof-1"), "weather-media-restore-drill-proof-1")
        with self.assertRaises(SystemExit):
            helper.job_name("Bad_Id")


if __name__ == "__main__":
    unittest.main()
