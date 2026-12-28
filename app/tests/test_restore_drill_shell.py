# SPDX-License-Identifier: MIT
"""Exercise the operator wrapper with stub executables; never contact a cluster."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/restore-drill.sh"
COMPLETE = {"conditions": [{"type": "Complete", "status": "True"}], "succeeded": 1}
FAILED = {"conditions": [{"type": "Failed", "status": "True"}], "failed": 1}
RECEIPT = 'weather_pg_restore_drill_receipt {"result":"pass"}'

STUB = r"""
import json, os, sys, time
from pathlib import Path

home = Path(os.environ["STUB_HOME"])
config = json.loads((home / "config.json").read_text())
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with (home / "calls.jsonl").open("a") as stream:
    stream.write(json.dumps({"tool": tool, "args": args}) + "\n")
if tool == "sleep":
    if config.get("real_sleep"):
        time.sleep(float(args[0]))
    sys.exit(0)
assert args[:4] == ["--context", "test-cluster", "--namespace", "weather"]
assert args[4].startswith("--request-timeout=")
args = args[5:]
if args[:2] == ["get", "jobs"]:
    response = config.get("inventory", {"items": []})
elif args[:2] == ["get", "clusters.postgresql.cnpg.io"]:
    assert args[2:] == ["weather-pg-restore-drill-copy", "--ignore-not-found", "-o", "name"]
    response = config.get("copy", "gone")
elif args[0] == "create":
    response = config.get("create", "created")
elif args[0] == "get":
    assert args[1:] == ["job/weather-pg-restore-drill-test", "--ignore-not-found", "-o", "json"]
    counter = home / "counter"
    index = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(index + 1))
    statuses = config["statuses"]
    response = statuses[min(index, len(statuses) - 1)]
elif args[0] == "logs":
    response = config["logs"]
else:
    raise AssertionError(args)
if response == "error":
    print("synthetic API failure", file=sys.stderr)
    sys.exit(1)
if response == "hang":
    time.sleep(30)
if response == "gone":
    sys.exit(0)
print(json.dumps(response) if isinstance(response, dict) else response)
"""


class RestoreDrillShellTests(unittest.TestCase):
    def run_drill(self, config=None, *, env=None, run_id="test"):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            for name in ("kubectl", "sleep"):
                executable = home / name
                executable.write_text(f"#!{sys.executable}\n{STUB}")
                executable.chmod(0o755)
            settings = {"statuses": [{"status": COMPLETE}], "logs": RECEIPT}
            settings.update(config or {})
            (home / "config.json").write_text(json.dumps(settings))
            environment = {
                **os.environ,
                "PATH": f"{home}:{os.environ['PATH']}",
                "STUB_HOME": directory,
                "KUBE_CONTEXT": "test-cluster",
                "RESTORE_DRILL_TIMEOUT_SECONDS": "90",
                "RESTORE_DRILL_POLL_SECONDS": "2",
                "RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS": "15",
                **(env or {}),
            }
            result = subprocess.run(
                ["bash", str(SCRIPT), "run", run_id],
                capture_output=True,
                text=True,
                env=environment,
                timeout=120,
            )
            calls_file = home / "calls.jsonl"
            calls = (
                [json.loads(line) for line in calls_file.read_text().splitlines()]
                if calls_file.exists()
                else []
            )
            return result, calls

    def assert_no_create(self, calls):
        self.assertFalse(any("create" in call["args"] for call in calls))

    def test_pending_and_retrying_jobs_pause_until_terminal_condition(self):
        result, calls = self.run_drill(
            {
                "statuses": [
                    {"status": {}},
                    {"status": {"failed": 1}},
                    {"status": {"conditions": [{"type": "Complete", "status": "False"}]}},
                    {"status": COMPLETE},
                ]
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(RECEIPT, result.stdout)
        self.assertEqual([c["args"] for c in calls if c["tool"] == "sleep"], [["2"]] * 3)
        for call in calls:
            if call["tool"] == "kubectl":
                self.assertEqual(call["args"][4], "--request-timeout=15s")
        self.assertIn("drill", calls[-1]["args"])

    def test_refuses_database_and_media_jobs_before_creation(self):
        jobs = [
            {"metadata": {"name": "weather-pg-restore-drill-sample"}},
            {"metadata": {"name": "weather-media-restore-drill-sample"}},
            {
                "metadata": {
                    "name": "custom-job",
                    "ownerReferences": [{"kind": "CronJob", "name": "weather-media-restore-drill"}],
                }
            },
            {
                "metadata": {"name": "custom-job"},
                "spec": {
                    "template": {
                        "metadata": {"labels": {"weather.vallery.net/restore-drill": "media"}}
                    }
                },
            },
            {
                "metadata": {"name": "custom-job"},
                "spec": {
                    "template": {
                        "metadata": {
                            "labels": {"weather.vallery.net/restore-drill-runner": "weather-pg"}
                        }
                    }
                },
            },
        ]
        for job in jobs:
            for status in ({}, {"active": 1}, {"failed": 1}, {**COMPLETE, "active": 1}):
                with self.subTest(job=job, status=status):
                    result, calls = self.run_drill(
                        {"inventory": {"items": [{**job, "status": status}]}}
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("another database or media drill is active", result.stderr)
                    self.assert_no_create(calls)

    def test_finished_drills_and_unrelated_active_jobs_allow_run(self):
        result, _ = self.run_drill(
            {
                "inventory": {
                    "items": [
                        {"metadata": {"name": "weather-pg-restore-drill-old"}, "status": COMPLETE},
                        {"metadata": {"name": "weather-media-restore-drill-old"}, "status": FAILED},
                        {"metadata": {"name": "unrelated-job"}, "status": {"active": 1}},
                    ]
                }
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inventory_failure_is_closed(self):
        for inventory in ("error", "not json", {}):
            with self.subTest(inventory=inventory):
                result, calls = self.run_drill({"inventory": inventory})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("drill Job", result.stderr)
                self.assert_no_create(calls)

    def test_job_gone_and_api_failure_stop_without_repolling(self):
        for status, message in (("gone", "is gone"), ("error", "API unavailable")):
            with self.subTest(status=status):
                result, calls = self.run_drill({"statuses": [status]})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(any(c["tool"] == "sleep" for c in calls))
                self.assertFalse(any("logs" in c["args"] for c in calls))

    def test_retained_database_copy_refuses_creation_without_active_job(self):
        result, calls = self.run_drill(
            {"copy": "cluster.postgresql.cnpg.io/weather-pg-restore-drill-copy"}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "database drill copy weather-pg-restore-drill-copy already exists", result.stderr
        )
        self.assert_no_create(calls)

    def test_database_copy_api_error_or_hang_fails_closed(self):
        for response in ("error", "hang"):
            with self.subTest(response=response):
                result, calls = self.run_drill(
                    {"copy": response}, env={"RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS": "10"}
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot check database drill copy: API unavailable", result.stderr)
                self.assert_no_create(calls)

    def test_total_timeout_caps_pause_and_does_not_delete_job(self):
        result, calls = self.run_drill(
            {"statuses": [{"status": {}}], "real_sleep": True},
            # Leave room for subprocess startup under shared-runner load; the long
            # requested pause still has to be capped by the remaining total budget.
            env={"RESTORE_DRILL_TIMEOUT_SECONDS": "20", "RESTORE_DRILL_POLL_SECONDS": "60"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("total timeout", result.stderr)
        pauses = [int(c["args"][0]) for c in calls if c["tool"] == "sleep"]
        self.assertEqual(len(pauses), 1)
        self.assertLessEqual(pauses[0], 20)
        self.assertGreater(pauses[0], 0)
        self.assertFalse(any("delete" in c["args"] for c in calls))
        self.assertTrue(
            all(
                0 < int(c["args"][4].removeprefix("--request-timeout=").removesuffix("s")) <= 20
                for c in calls
                if c["tool"] == "kubectl"
            )
        )

    def test_hung_api_process_is_bounded_independently_of_kubectl(self):
        result, calls = self.run_drill(
            {"statuses": ["hang"]}, env={"RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS": "10"}
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("request timed out", result.stderr)
        self.assertFalse(any(c["tool"] == "sleep" for c in calls))

    def test_failed_job_prints_receipt_and_exits_nonzero(self):
        receipt = 'weather_pg_restore_drill_receipt {"result":"fail"}'
        result, _ = self.run_drill({"statuses": [{"status": FAILED}], "logs": receipt})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(receipt, result.stdout)
        self.assertIn("job/weather-pg-restore-drill-test failed", result.stderr)

    def test_missing_receipt_or_unavailable_logs_fail(self):
        cases = (("ordinary log line", "no receipt"), ("error", "cannot read receipt"))
        for logs, message in cases:
            with self.subTest(logs=logs):
                result, _ = self.run_drill({"logs": logs})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_creation_failure_does_not_wait(self):
        result, calls = self.run_drill({"create": "error"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inspect it before retrying", result.stderr)
        self.assertEqual(len(calls), 3)

    def test_invalid_settings_or_id_do_not_contact_cluster(self):
        for env in (
            {"RESTORE_DRILL_TIMEOUT_SECONDS": "0"},
            {"RESTORE_DRILL_POLL_SECONDS": "-1"},
            {"RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS": "1m"},
        ):
            with self.subTest(env=env):
                result, calls = self.run_drill(env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])
        result, calls = self.run_drill(run_id="invalid/name")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])
