# SPDX-License-Identifier: MIT
"""Security and data-custody invariants; no database or cluster is started here."""

import datetime as dt
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yaml
from weather.db import connection
from weather.db.connection import DatabaseConfigurationError

ROOT = Path(__file__).resolve().parents[2]
# A PostgreSQL 16.16 trixie build of the mirrored CNPG image: CNPG reads the major
# version from the tag and rejects a digest-only imageName; the digest decides the pull.
PG_IMAGE_PIN = (
    r"^registry\.vallery\.net/jvallery/[a-z0-9-]+"
    r":16\.16-[0-9a-z-]*standard-trixie[0-9a-z-]*@sha256:[0-9a-f]{64}$"
)
spec = importlib.util.spec_from_file_location(
    "restore_drill", ROOT / "deploy/k8s/restore-drill/restore_drill.py"
)
drill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(drill)


class DatabaseManifestTests(unittest.TestCase):
    def test_drill_source_binding_and_fail_closed_override(self):
        environment = {
            "JOB_NAME": "weather-pg-restore-drill-test",
            "JOB_UID": "test-uid",
            "DATABASE_CREDENTIAL_DIRECTORY": "/unused",
            "EDITORIAL_CREDENTIAL_DIRECTORY": "/unused-editorial",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(drill, "Kube"),
            patch.object(Path, "read_text", return_value="unused"),
        ):
            # A default-binding rollback works even before the image has the new helper.
            with patch.dict(connection.__dict__):
                del connection.database_host
                self.assertEqual(drill.Drill().source_host, "weather-pg-ro")
                os.environ["DATABASE_HOST"] = "recovered-pg-ro"
                with self.assertRaises(ImportError):
                    drill.Drill()
            os.environ["DATABASE_HOST"] = "recovered-pg-ro"
            self.assertEqual(drill.Drill().source_host, "recovered-pg-ro")
            os.environ["DATABASE_HOST"] = ""
            with self.assertRaises(DatabaseConfigurationError):
                drill.Drill()

    def test_role_probe_has_only_the_five_logins_and_ca_without_api_access(self):
        probe = yaml.safe_load((ROOT / "deploy/acceptance/restore/role-logins.yaml").read_text())
        pod = probe["spec"]["template"]["spec"]
        self.assertEqual(pod["imagePullSecrets"], [{"name": "zot-origin-cluster-pull"}])
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod["enableServiceLinks"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod["securityContext"]["runAsUser"], 26)
        projected = pod["volumes"][0]["projected"]
        self.assertEqual(
            {source["secret"]["name"] for source in projected["sources"]},
            {
                "weather-pg-" + role
                for role in ("migrator", "ingest", "worker", "api", "editor", "ca")
            },
        )
        container = pod["containers"][0]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertEqual(
            next(e["value"] for e in container["env"] if e["name"] == "PGSSLMODE"), "verify-full"
        )

    def test_production_retention_and_authority(self):
        cluster = yaml.safe_load((ROOT / "deploy/k8s/database/cluster.yaml").read_text())
        self.assertEqual(
            cluster["metadata"]["annotations"]["argocd.argoproj.io/sync-options"],
            "Prune=false,Delete=false",
        )
        self.assertEqual(
            cluster["spec"]["inheritedMetadata"]["annotations"]["argocd.argoproj.io/sync-options"],
            "Prune=false,Delete=false",
        )
        self.assertEqual(cluster["spec"]["instances"], 3)
        self.assertRegex(cluster["spec"]["imageName"], PG_IMAGE_PIN)
        self.assertEqual(cluster["spec"]["imagePullSecrets"], [{"name": "zot-origin-cluster-pull"}])
        self.assertFalse(cluster["spec"]["enableSuperuserAccess"])
        self.assertEqual(cluster["spec"]["affinity"]["podAntiAffinityType"], "required")
        self.assertEqual(
            cluster["spec"]["affinity"]["topologyKey"], "topology.vallery.net/proxmox-host"
        )
        self.assertEqual(cluster["spec"]["postgresql"]["parameters"]["archive_timeout"], "300s")
        parameters = cluster["spec"]["postgresql"]["parameters"]
        # Slot-retained WAL must stay bounded, or a stalled slot fills the volume.
        self.assertEqual(parameters["max_slot_wal_keep_size"], "5GB")
        self.assertEqual(parameters["log_error_verbosity"], "terse")
        self.assertEqual(parameters["log_parameter_max_length"], "0")
        self.assertEqual(parameters["log_parameter_max_length_on_error"], "0")
        self.assertEqual(parameters["log_statement"], "none")
        self.assertEqual(parameters["log_min_error_statement"], "panic")
        self.assertEqual(parameters["log_min_duration_statement"], "-1")
        self.assertEqual(parameters["log_duration"], "off")
        self.assertNotIn("retentionPolicy", cluster["spec"].get("backup", {}))
        roles = cluster["spec"]["managed"]["roles"]
        self.assertEqual(
            {r["name"] for r in roles},
            {"weather_ingest", "weather_worker", "weather_api", "weather_editor"},
        )
        for role in roles:
            self.assertTrue(role["login"])
            self.assertFalse(any(role[k] for k in ("superuser", "createdb", "createrole")))
        self.assertEqual(
            next(r for r in roles if r["name"] == "weather_api")["connectionLimit"], 40
        )

    def test_data_checksums_are_kept_and_the_offline_job_is_guarded(self):
        # weather#354: a re-bootstrap keeps page checksums, and the one-off conversion Job
        # writes only to a cleanly shut down volume, as the data owner, outside deploy/k8s.
        cluster = yaml.safe_load((ROOT / "deploy/k8s/database/cluster.yaml").read_text())
        self.assertIs(cluster["spec"]["bootstrap"]["initdb"]["dataChecksums"], True)
        path = ROOT / "deploy/maintenance/pg-checksums-job.yaml"
        job = yaml.safe_load(path.read_text())
        pod = job["spec"]["template"]["spec"]
        (container,) = pod["containers"]
        script = container["command"][-1]
        self.assertIn('"shut down"|"shut down in recovery") ;;', script)
        self.assertIn("--enable", script)
        self.assertEqual(pod["securityContext"]["runAsUser"], 26)
        self.assertNotIn("fsGroup", pod["securityContext"])
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertIn("ttlSecondsAfterFinished", job["spec"])
        self.assertEqual(pod["volumes"][0]["persistentVolumeClaim"]["claimName"], "__INSTANCE__")
        rendered = sorted((ROOT / "deploy/k8s").rglob("*.yaml"))
        self.assertFalse(any("pg-checksums" in p.read_text() for p in rendered))

    def test_wal_archiver_is_the_nas_backed_archive_store(self):
        # weather#334: base backups and WAL go to the NAS-backed Garage bucket, and the
        # retired store stays declared, keeps its history and is never pruned.
        cluster = yaml.safe_load((ROOT / "deploy/k8s/database/cluster.yaml").read_text())
        archive = yaml.safe_load(
            (ROOT / "deploy/k8s/database/object-store-archive.yaml").read_text()
        )
        archiver = [p for p in cluster["spec"]["plugins"] if p.get("isWALArchiver")]
        self.assertEqual(len(archiver), 1)
        self.assertEqual(archiver[0]["parameters"]["barmanObjectName"], "weather-pg-archive")
        self.assertEqual(archiver[0]["parameters"]["serverName"], "weather-pg")
        self.assertEqual(archive["metadata"]["name"], "weather-pg-archive")
        self.assertEqual(
            archive["metadata"]["annotations"]["argocd.argoproj.io/sync-options"],
            "Prune=false,Delete=false",
        )
        conf = archive["spec"]["configuration"]
        self.assertEqual(conf["endpointURL"], "http://garage-hdd.garage-hdd.svc.cluster.local:3900")
        self.assertEqual(conf["destinationPath"], "s3://weather-pg-archive/cnpg")
        self.assertEqual(
            {r["name"] for r in conf["s3Credentials"].values()},
            {"weather-pg-archive-s3-writer"},
        )
        self.assertEqual(archive["spec"]["retentionPolicy"], "7d")
        policy = yaml.safe_load((ROOT / "deploy/k8s/database/recovery-policy.yaml").read_text())
        self.assertEqual(policy["data"]["recovery.pitr_window_days"], "7")
        kustomization = yaml.safe_load(
            (ROOT / "deploy/k8s/database/kustomization.yaml").read_text()
        )
        for name in ("object-store-archive.yaml", "object-store-local.yaml"):
            self.assertIn(name, kustomization["resources"])
        local = yaml.safe_load((ROOT / "deploy/k8s/database/object-store-local.yaml").read_text())
        self.assertEqual(local["metadata"]["name"], "weather-pg-local")
        self.assertEqual(
            local["metadata"]["annotations"]["argocd.argoproj.io/sync-options"],
            "Prune=false,Delete=false",
        )
        self.assertEqual(
            local["metadata"]["annotations"]["storage.vallery.net/lifecycle"], "retired-history"
        )
        self.assertNotIn("retentionPolicy", local["spec"])
        # The sidecar env and resources match, so the repoint changes no instance pod spec.
        self.assertEqual(
            archive["spec"]["instanceSidecarConfiguration"],
            local["spec"]["instanceSidecarConfiguration"],
        )

    def _copy(self, owner=None):
        return yaml.safe_load(drill.manifest("proof-1", "2026-11-30", owner))

    def test_drill_restores_from_the_b2_custody_copy_with_the_reader_only(self):
        store = yaml.safe_load((ROOT / "deploy/acceptance/restore/drill.yaml").read_text())
        self.assertEqual(store["kind"], "ObjectStore")
        self.assertEqual(store["metadata"]["name"], drill.READER_STORE)
        # Argo CD keeps the store; it carries no drill label, so a drill sweep never matches it.
        self.assertNotIn(drill.LABEL, store["metadata"].get("labels", {}))
        conf = store["spec"]["configuration"]
        self.assertEqual(conf["destinationPath"], drill.SOURCE_PATH)
        self.assertTrue(
            conf["destinationPath"].startswith("s3://object-custody-vallery/object-custody/")
        )
        self.assertIn("backblazeb2.com", conf["endpointURL"])
        self.assertEqual({r["name"] for r in conf["s3Credentials"].values()}, {drill.READER_SECRET})
        self.assertNotIn("retentionPolicy", store["spec"])
        self.assertNotIn("garage", (ROOT / "deploy/acceptance/restore/drill.yaml").read_text())
        cluster = self._copy()
        self.assertEqual(cluster["kind"], "Cluster")
        self.assertEqual(cluster["metadata"]["name"], drill.COPY)
        self.assertEqual(cluster["metadata"]["ownerReferences"], [])
        self.assertEqual(cluster["metadata"]["labels"][drill.LABEL], "proof-1")
        self.assertNotIn("annotations", cluster["metadata"])
        for absent in ("plugins", "backup", "managed", "env", "envFrom", "projectedVolumeTemplate"):
            self.assertNotIn(absent, cluster["spec"])
        self.assertEqual(set(cluster["spec"]["bootstrap"]["recovery"]), {"source"})
        self.assertRegex(cluster["spec"]["imageName"], PG_IMAGE_PIN)
        self.assertEqual(
            cluster["spec"]["storage"]["storageClass"], "longhorn-v1-bulk-disposable-r1"
        )
        (external,) = cluster["spec"]["externalClusters"]
        self.assertEqual(external["name"], cluster["spec"]["bootstrap"]["recovery"]["source"])
        self.assertEqual(
            external["plugin"]["parameters"],
            {"barmanObjectName": drill.READER_STORE, "serverName": "weather-pg"},
        )
        self.assertEqual(set(cluster["spec"]["inheritedMetadata"]), {"labels"})
        self.assertEqual(cluster["spec"]["postgresql"]["parameters"]["log_statement"], "none")

    def test_drill_reads_the_recovery_log_from_the_job_or_else_the_init_container(self):
        class Kube:
            def __init__(self, job_pods):
                self.job_pods, self.read = job_pods, []

            def request(self, method, path, query=None, raw=False):
                if not raw:
                    return {"items": [{"metadata": {"name": name}} for name in self.job_pods]}
                self.read.append((path.split("/")[-2], query["container"]))
                return "log"

        for job_pods, expected in (
            (["copy-1-full-recovery-x"], ("copy-1-full-recovery-x", "full-recovery")),
            ([], (drill.COPY + "-1", "bootstrap-instance")),
        ):
            run = drill.Drill.__new__(drill.Drill)
            run.name, run.kube = drill.COPY, Kube(job_pods)
            self.assertEqual(run.recovery_log(), "log")
            self.assertEqual(run.kube.read, [expected])

    def test_drill_retries_the_copy_while_its_pod_is_replaced(self):
        calls = []

        async def counts(dsn, cutoff):
            calls.append(cutoff)
            if len(calls) == 1:
                raise ConnectionRefusedError
            return {"rows": {}}

        with patch.object(drill, "counts", counts), patch.object(drill.time, "sleep"):
            run = drill.Drill.__new__(drill.Drill)
            self.assertEqual(run.copy_counts({}, None), {"rows": {}})
        self.assertEqual(len(calls), 2)

    def test_drill_copy_is_owned_by_its_job(self):
        owner = {"apiVersion": "batch/v1", "kind": "Job", "name": "j", "uid": "u"}
        self.assertEqual(self._copy(owner)["metadata"]["ownerReferences"], [owner])

    def test_operation_cannot_inject_names_or_labels(self):
        for job in ("weather-pg-restore-drill-UPPER", "bad'name", "a" * 25, "x-", ""):
            with self.assertRaises(ValueError):
                drill.operation_from(job)
        self.assertEqual(drill.operation_from("weather-pg-restore-drill-29412345"), "29412345")
        self.assertEqual(drill.operation_from("weather-pg-restore-drill-proof-1"), "proof-1")
        with self.assertRaises(ValueError):
            drill.manifest("../weather-pg", "2026-11-30", None)

    def test_drill_creates_only_its_one_fixed_name(self):
        # A template edited to another (production or look-alike) name is refused before any
        # request; the admission policy weather-restore-drill-boundary refuses it in the cluster.
        for name in ("weather-pg", "weather-pg-restore-drill-copy2"):
            text = drill.TEMPLATE.read_text().replace(
                "  name: weather-pg-restore-drill-copy\n", f"  name: {name}\n"
            )
            with (
                patch.object(drill, "TEMPLATE", Mock(read_text=Mock(return_value=text))),
                self.assertRaises(ValueError),
            ):
                drill.manifest("proof-1", "2026-11-30", None)

    def test_recovery_log_and_counts_decide_the_result(self):
        line = (
            '{"msg":"last completed transaction was at log time 2026-11-20 09:12:01.5+00"}\n'
            '{"msg":"last completed transaction was at log time 2026-11-20 09:13:02.25+00"}'
        )
        self.assertEqual(
            drill.last_transaction(line),
            dt.datetime(2026, 11, 20, 9, 13, 2, 250000, tzinfo=dt.UTC),
        )
        self.assertIsNone(drill.last_transaction("redo done"))
        rows = {"public_api.station": 1, "public_api.obs_st": 1440, "public_api.rapid_wind": 28800}
        rows.update(dict.fromkeys(drill.HISTORY, 4))
        self.assertEqual(drill.compare(rows, dict(rows)), [])
        self.assertEqual(len(drill.compare(rows, {**rows, "public_api.obs_st": 1439})), 1)
        self.assertEqual(len(drill.compare({}, rows)), 6)
        for name in drill.HISTORY:
            self.assertEqual(drill.compare({**rows, name: 3}, rows), [f"{name}: copy 3 source 4"])

    def test_drill_checks_installed_vector_against_the_restored_images_default(self):
        rows = {"public_api.station": 1, "public_api.obs_st": 1440, "public_api.rapid_wind": 28800}
        for installed, available, missing_history, expected in (
            ("0.8.7", "0.8.7", False, True),
            ("0.9.0", "0.9.0", False, True),
            ("0.8.6", "0.8.7", False, False),
            (None, "0.8.7", False, False),
            (None, None, False, False),
            ("0.9.0", "0.9.0", True, False),
        ):
            with self.subTest(installed=installed, available=available):
                runner = drill.Drill.__new__(drill.Drill)
                runner.name, runner.ca, runner.credentials = drill.COPY, "unused", {}
                runner.editorial_credentials = {"user": "editor-test"}
                runner.source_host = "recovered-pg-ro"
                runner.receipt, runner.max_rpo, runner.max_rto = {}, 86400, 86400
                runner.get_copy = Mock(return_value=None)
                runner.create, runner.delete = Mock(), Mock()
                point = drill.now() - dt.timedelta(minutes=5)
                runner.wait_healthy = Mock(return_value=point)
                copy = {
                    "rows": dict(rows),
                    "in_recovery": False,
                    "vector": installed,
                    "vector_default": available,
                    "newest_rapid_wind": point,
                }
                # Production's version cannot mask a stale restored extension.
                source = {**copy, "rows": dict(rows), "vector": "0.8.7", "vector_default": "0.8.7"}
                history = dict.fromkeys(drill.HISTORY, 4)
                restored_history = {**history, "weather.editorial_revision": 4 - missing_history}
                with (
                    patch.object(
                        drill, "counts", AsyncMock(side_effect=[copy, copy, source])
                    ) as counts,
                    patch.object(
                        drill, "history_counts", AsyncMock(side_effect=[restored_history, history])
                    ) as history_counts,
                    patch.object(drill.ssl, "create_default_context") as tls,
                    patch("builtins.print"),
                ):
                    self.assertEqual(runner.run(), expected)
                    self.assertEqual(counts.call_args.args[0]["host"], "recovered-pg-ro")
                    self.assertIs(counts.call_args.args[0]["ssl"], tls.return_value)
                    self.assertNotIn("user", counts.call_args.args[0])
                    history_calls = history_counts.call_args_list
                    self.assertEqual(history_calls[0].kwargs, {"standby": False})
                    self.assertEqual(history_calls[1].kwargs, {"standby": True})
                    self.assertEqual(history_calls[1].args[0]["host"], "recovered-pg-ro")
                    self.assertEqual(history_calls[1].args[0]["user"], "editor-test")
                    self.assertIs(history_calls[1].args[0]["ssl"], tls.return_value)
                    self.assertEqual(history_calls[0].args[1], point - drill.MARGIN)
                    self.assertEqual(history_calls[1].args[1], point - drill.MARGIN)
                self.assertEqual(runner.receipt["vector"], installed)
                self.assertEqual(runner.receipt["vector_default"], available)
                self.assertEqual(
                    runner.receipt["vector_matches"], bool(available) and installed == available
                )
                self.assertEqual(runner.delete.called, expected)
                self.assertEqual(runner.receipt["rows_match"], not missing_history)
                self.assertEqual(
                    runner.receipt["rows"]["weather.editorial_revision"],
                    {"copy": 4 - missing_history, "source": 4},
                )

    def test_drill_fails_above_either_24_hour_limit(self):
        cronjob = yaml.safe_load((ROOT / "deploy/k8s/restore-drill/cronjob.yaml").read_text())
        pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        environment = {
            e["name"]: e.get("value", "restore-drill-test") for e in pod["containers"][0]["env"]
        }
        started = dt.datetime(2026, 12, 29, 11, 40, tzinfo=dt.UTC)
        # The CronJob's values, then the defaults of a run without them.
        for drop in ((), ("MAX_RPO_SECONDS", "MAX_RTO_SECONDS")):
            for rpo, rto, passes in (
                (86399, 60, True),
                (86400, 60, True),
                (86401, 60, False),
                (60, 86399, True),
                (60, 86401, False),
            ):
                with (
                    self.subTest(rpo=rpo, rto=rto, defaults=bool(drop)),
                    patch.dict(
                        os.environ,
                        {k: v for k, v in environment.items() if k not in drop},
                        clear=True,
                    ),
                    patch.object(drill, "Kube"),
                    patch.object(Path, "read_text", return_value="unused"),
                    patch.object(drill.ssl, "create_default_context"),
                    patch("builtins.print"),
                ):
                    runner = drill.Drill()
                    runner.get_copy = Mock(return_value=None)
                    runner.create, runner.delete = Mock(), Mock()
                    point = started - dt.timedelta(seconds=rpo)
                    runner.wait_healthy = Mock(return_value=point)
                    clock = [started, started, started + dt.timedelta(seconds=rto)]
                    counts = {
                        "rows": dict.fromkeys((*drill.WHOLE, *drill.WINDOWED), 1),
                        "in_recovery": False,
                        "vector": "0.8.7",
                        "vector_default": "0.8.7",
                        "newest_rapid_wind": point,
                    }
                    with (
                        patch.object(
                            drill, "now", side_effect=lambda c=clock: c.pop(0) if c[1:] else c[0]
                        ),
                        patch.object(
                            drill,
                            "counts",
                            AsyncMock(
                                side_effect=lambda *_a, c=counts: {**c, "rows": {**c["rows"]}}
                            ),
                        ),
                        patch.object(
                            drill,
                            "history_counts",
                            AsyncMock(return_value=dict.fromkeys(drill.HISTORY, 1)),
                        ),
                    ):
                        self.assertEqual(runner.run(), passes)
                    receipt = runner.receipt
                    self.assertNotIn("error", receipt)
                    self.assertEqual((receipt["rpo_seconds"], receipt["rto_seconds"]), (rpo, rto))
                    self.assertEqual(receipt["max_rpo_seconds"], 86400)
                    self.assertEqual(receipt["max_rto_seconds"], 86400)
                    self.assertEqual(receipt["rpo_within_target"], rpo <= 86400)
                    self.assertEqual(receipt["rto_within_target"], rto <= 86400)

    def test_history_failure_preserves_evidence_and_refuses_primary_service(self):
        for host in ("recovered-pg-rw", "recovered-pg-ro"):
            with self.subTest(host=host):
                runner = drill.Drill.__new__(drill.Drill)
                runner.name, runner.ca, runner.credentials = drill.COPY, "unused", {}
                runner.editorial_credentials = {"user": "editor-test"}
                runner.source_host = host
                runner.receipt, runner.max_rpo, runner.max_rto = {}, 86400, 86400
                runner.get_copy = Mock(return_value=None)
                runner.create, runner.delete = Mock(), Mock()
                point = drill.now() - dt.timedelta(minutes=5)
                runner.wait_healthy = Mock(return_value=point)
                rows = dict.fromkeys((*drill.WHOLE, *drill.WINDOWED), 1)
                copy = {"rows": dict(rows), "newest_rapid_wind": point}
                source = {"rows": dict(rows)}
                history = dict.fromkeys(drill.HISTORY, 2)
                with (
                    patch.object(drill, "counts", AsyncMock(side_effect=[copy, copy, source])),
                    patch.object(
                        drill,
                        "history_counts",
                        AsyncMock(
                            side_effect=[
                                history,
                                RuntimeError("synthetic private connection detail"),
                            ]
                        ),
                    ) as history_counts,
                    patch.object(drill.ssl, "create_default_context"),
                    patch("builtins.print") as output,
                ):
                    self.assertFalse(runner.run())
                self.assertEqual(history_counts.await_count, 1 if host.endswith("-rw") else 2)
                self.assertEqual(runner.receipt["step"], "read standby history")
                self.assertEqual(runner.receipt["error"], "RuntimeError")
                self.assertEqual(runner.receipt["result"], "fail")
                self.assertEqual(
                    runner.receipt["history_cutoff"], (point - drill.MARGIN).isoformat()
                )
                self.assertEqual(
                    runner.receipt["rows"]["weather.video"], {"copy": 2, "source": None}
                )
                self.assertEqual(
                    runner.receipt["rows"]["public_api.station"], {"copy": 1, "source": 1}
                )
                self.assertNotIn("synthetic private connection detail", str(output.call_args_list))
                runner.delete.assert_not_called()

    def test_history_counts_are_readonly_through_cutoff_and_require_a_standby(self):
        cutoff = drill.now() - drill.MARGIN
        for standby, in_recovery in ((False, False), (True, True), (True, False)):
            with self.subTest(standby=standby, in_recovery=in_recovery):
                conn = AsyncMock()
                transaction = Mock(return_value=AsyncMock())
                conn.transaction = transaction
                conn.fetchval.side_effect = ([in_recovery] if standby else []) + [2, 3, 4]
                client = Mock(connect=AsyncMock(return_value=conn))
                with patch.dict(sys.modules, {"asyncpg": client}):
                    if standby and not in_recovery:
                        with self.assertRaisesRegex(RuntimeError, "not a standby"):
                            drill.asyncio.run(drill.history_counts({}, cutoff, standby=True))
                        conn.fetchval.assert_awaited_once_with("SELECT pg_is_in_recovery()")
                    else:
                        result = drill.asyncio.run(
                            drill.history_counts({}, cutoff, standby=standby)
                        )
                        self.assertEqual(list(result.values()), [2, 3, 4])
                        for name, column in drill.HISTORY.items():
                            conn.fetchval.assert_any_await(
                                f"SELECT count(*) FROM {name} WHERE {column} <= $1", cutoff
                            )
                transaction.assert_called_once_with(isolation="repeatable_read", readonly=True)
                transaction.return_value.__aexit__.assert_awaited_once()
                conn.close.assert_awaited_once()

    def test_counts_reads_the_available_version_from_the_same_connection(self):
        conn = AsyncMock()
        point = drill.now()
        conn.fetchval.side_effect = [1, 1440, 28800, False, "0.8.7", "0.9.0", point]
        client = Mock(connect=AsyncMock(return_value=conn))
        with patch.dict(sys.modules, {"asyncpg": client}):
            result = drill.asyncio.run(drill.counts({"host": "copy"}, point))
        self.assertEqual((result["vector"], result["vector_default"]), ("0.8.7", "0.9.0"))
        conn.execute.assert_awaited_once_with("SET default_transaction_read_only = on")
        conn.fetchval.assert_any_await(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
        )
        conn.close.assert_awaited_once()

    def test_cronjob_runs_the_drill_weekly(self):
        base = ROOT / "deploy/k8s/restore-drill"
        kustomization = yaml.safe_load((base / "kustomization.yaml").read_text())
        root = yaml.safe_load((ROOT / "deploy/k8s/kustomization.yaml").read_text())
        self.assertIn("restore-drill", root["resources"])
        self.assertIn("drill.yaml", kustomization["resources"])
        self.assertEqual(
            kustomization["configMapGenerator"][0]["files"], ["restore_drill.py", "copy.yaml"]
        )
        self.assertEqual(
            (ROOT / "deploy/acceptance/restore/drill.yaml").resolve(),
            (base / "drill.yaml").resolve(),
        )
        cron = yaml.safe_load((base / "cronjob.yaml").read_text())
        self.assertEqual(cron["metadata"]["name"], "weather-pg-restore-drill")
        self.assertFalse(cron["spec"]["suspend"])
        self.assertEqual(cron["spec"]["concurrencyPolicy"], "Forbid")
        minute, hour, dom, month, dow = cron["spec"]["schedule"].split()
        self.assertEqual((dom, month), ("*", "*"))
        self.assertTrue(dow.isdigit() and minute.isdigit() and hour.isdigit())
        job = cron["spec"]["jobTemplate"]["spec"]
        self.assertEqual(job["backoffLimit"], 0)
        self.assertGreater(job["ttlSecondsAfterFinished"], 0)
        pod = job["template"]["spec"]
        self.assertEqual(pod["serviceAccountName"], "weather-pg-restore-drill")
        self.assertEqual(
            [s["secret"]["name"] for s in pod["volumes"][1]["projected"]["sources"]],
            ["weather-pg-api", "weather-pg-ca"],
        )
        editorial = next(v for v in pod["volumes"] if v["name"] == "editorial")
        self.assertEqual(
            editorial["projected"]["sources"],
            [
                {
                    "secret": {
                        "name": "weather-pg-editor",
                        "items": [
                            {"key": "username", "path": "username"},
                            {"key": "password", "path": "password"},
                        ],
                    }
                }
            ],
        )
        mount = next(m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "editorial")
        self.assertTrue(mount["readOnly"])
        for container in pod["initContainers"]:
            self.assertNotIn("editorial", [m["name"] for m in container.get("volumeMounts", [])])

    def test_role_has_no_unnamed_write_or_read_of_clusters_and_nothing_on_stores(self):
        rbac = list(yaml.safe_load_all((ROOT / "deploy/k8s/restore-drill/rbac.yaml").read_text()))
        self.assertEqual({o["kind"] for o in rbac}, {"ServiceAccount", "Role", "RoleBinding"})
        role = next(o for o in rbac if o["kind"] == "Role")
        for rule in role["rules"]:
            self.assertNotIn("*", rule["verbs"])
            self.assertNotIn("*", rule["resources"])
            for resource in ("secrets", "objectstores", "persistentvolumes", "rolebindings"):
                self.assertNotIn(resource, rule["resources"])
            # Every verb that changes or deletes an object is bound to a name, except create,
            # which RBAC cannot bind and the admission policy bounds.
            if set(rule["verbs"]) & {"delete", "deletecollection", "update", "patch"}:
                self.assertEqual(rule.get("resourceNames"), [drill.COPY], rule)
                self.assertNotIn("deletecollection", rule["verbs"])
            if "clusters" in rule["resources"] and rule["verbs"] != ["create"]:
                self.assertEqual(rule.get("resourceNames"), [drill.COPY], rule)
        verbs = {(r, v) for rule in role["rules"] for r in rule["resources"] for v in rule["verbs"]}
        self.assertEqual(
            {(r, v) for r, v in verbs if v not in ("get", "list")},
            {("clusters", "create"), ("clusters", "delete")},
        )

    def test_drill_isolation_admits_only_b2_tls_the_api_port_and_the_runner(self):
        text = (ROOT / "deploy/k8s/restore-drill/network-policy.yaml").read_text()
        policies = {p["metadata"]["name"]: p["spec"] for p in yaml.safe_load_all(text)}
        instance = policies["weather-pg-restore-drill-instance"]
        self.assertEqual(
            {p["port"] for rule in instance["egress"] for p in rule["ports"]}, {53, 443, 6443}
        )
        public = next(r for r in instance["egress"] if r["ports"][0]["port"] == 443)
        self.assertIn("192.168.0.0/16", public["to"][0]["ipBlock"]["except"])
        # The API endpoint port is port-only, as in the production policy: no private address
        # is published, and every ipBlock in these policies is the public-only one above.
        for spec in policies.values():
            for rule in spec["egress"]:
                for peer in rule.get("to", []):
                    if "ipBlock" in peer:
                        self.assertEqual(peer["ipBlock"]["cidr"], "0.0.0.0/0")
        # The media drill's Job pods carry the drill label but no cnpg.io/cluster label.
        self.assertIn(
            {"key": "cnpg.io/cluster", "operator": "Exists"},
            instance["podSelector"]["matchExpressions"],
        )
        runner = policies["weather-pg-restore-drill-runner"]
        self.assertEqual(runner["ingress"], [])
        self.assertEqual(
            {p["port"] for rule in runner["egress"] for p in rule["ports"]}, {53, 5432, 6443}
        )

    def test_instance_api_egress_includes_endpoint_port_without_widening_clients(self):
        policies = list(
            yaml.safe_load_all((ROOT / "deploy/k8s/database/network-policies.yaml").read_text())
        )
        ports = {
            policy["metadata"]["name"]: {
                p["port"] for rule in policy["spec"]["egress"] for p in rule["ports"]
            }
            for policy in policies
        }
        self.assertEqual(ports["weather-pg"], {53, 3900, 5432, 6443, 8000})
        self.assertEqual(ports["weather-database-clients"], {53, 5432})
        # The instances reach only the NAS-backed Garage for S3, never the retired store.
        instance = next(p for p in policies if p["metadata"]["name"] == "weather-pg")
        self.assertEqual(
            instance["spec"]["podSelector"], {"matchLabels": {"cnpg.io/cluster": "weather-pg"}}
        )
        # No omitted/empty ports or port ranges may reopen general HTTPS egress.
        for rule in instance["spec"]["egress"]:
            self.assertTrue(rule["ports"])
            for port in rule["ports"]:
                self.assertEqual(set(port), {"port", "protocol"})
        # Only the API endpoint port retains a port-only rule.
        self.assertEqual(
            [rule for rule in instance["spec"]["egress"] if not rule.get("to")],
            [{"ports": [{"port": 6443, "protocol": "TCP"}]}],
        )
        s3 = next(r for r in instance["spec"]["egress"] if r["ports"][0]["port"] == 3900)
        self.assertEqual(
            s3["to"],
            [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "garage-hdd"}
                    },
                    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "garage-hdd"}},
                }
            ],
        )

    def test_migrate_is_a_wave_1_sync_hook_and_db_clients_follow_it(self):
        objects = [
            obj
            for path in sorted((ROOT / "deploy/k8s").rglob("*.yaml"))
            for obj in yaml.safe_load_all(path.read_text())
            if obj and obj.get("kind") in {"Deployment", "StatefulSet", "Job", "CronJob"}
        ]
        migrate = next(o for o in objects if o["metadata"]["name"] == "weather-migrate")
        annotations = migrate["metadata"]["annotations"]
        self.assertEqual(annotations["argocd.argoproj.io/hook"], "Sync")
        self.assertEqual(annotations["argocd.argoproj.io/sync-wave"], "1")
        # The hard cap: each wait (60 s connect, 120 s roles) bounds every attempt to 5 s
        # and fails sooner, and each migration statement has its own lock/statement timeout.
        self.assertEqual(migrate["spec"]["activeDeadlineSeconds"], 300)
        self.assertEqual(migrate["spec"]["backoffLimit"], 0)

        def database_secrets(workload: dict) -> set[str]:
            spec = workload["spec"]
            pod = (spec.get("jobTemplate", {}).get("spec", spec))["template"]["spec"]
            names = set()
            for volume in pod.get("volumes", []):
                names.add(volume.get("secret", {}).get("secretName"))
                for source in volume.get("projected", {}).get("sources", []):
                    names.add(source.get("secret", {}).get("name"))
            for container in pod.get("containers", []) + pod.get("initContainers", []):
                for env in container.get("env", []):
                    names.add(env.get("valueFrom", {}).get("secretKeyRef", {}).get("name"))
                for source in container.get("envFrom", []):
                    names.add(source.get("secretRef", {}).get("name"))
            return {n for n in names if n and n.startswith("weather-pg-")}

        # A client is anything labelled with a database role or holding a weather-pg Secret.
        clients = [
            o
            for o in objects
            if o is not migrate
            and (
                "weather.vallery.net/database-role" in o["metadata"].get("labels", {})
                or database_secrets(o)
            )
        ]
        self.assertIn("scheduler", {o["metadata"]["name"] for o in clients})
        for client in clients:
            wave = client["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave")
            self.assertGreaterEqual(int(wave or 0), 2, client["metadata"]["name"])
        scheduler = next(o for o in clients if o["metadata"]["name"] == "scheduler")
        self.assertEqual(scheduler["spec"]["replicas"], 1)
        # Two scheduler versions never overlap, so an old one cannot race a new topic.
        self.assertEqual(scheduler["spec"]["strategy"], {"type": "Recreate"})


if __name__ == "__main__":
    unittest.main()


class ApiManifestTests(unittest.TestCase):
    def test_api_reads_weather_pg_as_its_own_role_after_migrations(self):
        api = next(
            d
            for d in yaml.safe_load_all((ROOT / "deploy/k8s/application.yaml").read_text())
            if d["kind"] == "Deployment" and d["metadata"]["name"] == "api"
        )
        wave = api["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]
        self.assertGreaterEqual(int(wave), 2)
        pod = api["spec"]["template"]
        self.assertEqual(pod["metadata"]["labels"]["weather.vallery.net/database-role"], "api")
        selector = api["spec"]["selector"]["matchLabels"]
        self.assertNotIn("weather.vallery.net/database-role", selector)
        volumes = {v["name"]: v for v in pod["spec"]["volumes"]}
        self.assertEqual(
            [s["secret"]["name"] for s in volumes["database"]["projected"]["sources"]],
            ["weather-pg-api", "weather-pg-ca"],
        )
        self.assertEqual(volumes["cursor"]["secret"]["secretName"], "weather-api-cursor")
        # The almanac site Secret is a later prerequisite; its absence must never block pods.
        self.assertEqual(volumes["site"]["secret"], {**volumes["site"]["secret"], "optional": True})
        container = pod["spec"]["containers"][0]
        # A database outage must make pods unready, never restart them.
        self.assertEqual(container["startupProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(container["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/readyz")
