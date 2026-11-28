#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""weather#77 media restore drill: one run on demand. Operator convenience only.

The drill is the CronJob weather-media-restore-drill (deploy/acceptance/restore/media-drill.yaml,
rendered by deploy/k8s); everything runs in its one pod, which picks the drill day and prints the
receipt. This creates a Job from the CronJob, waits for it and prints the receipt line. It reads
Job status and the driver's log only, never Secret data.

  media_restore_drill.py run <id>   Job weather-media-restore-drill-<id>; exit 0 on a pass
"""

import argparse
import json
import re
import subprocess
import sys

CRONJOB = "weather-media-restore-drill"
BASE = ["kubectl", "--context", "vallery", "--namespace", "weather"]
RECEIPT = '"event": "weather_media_drill_receipt"'


def kubectl(*args: str) -> str:
    return subprocess.check_output([*BASE, *args], text=True).strip()


def job_name(run_id: str) -> str:
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,22}[a-z0-9])?", run_id):
        raise SystemExit("id: 1-24 character DNS slug")
    return f"{CRONJOB}-{run_id}"


def receipt(log: str) -> dict | None:
    for line in log.splitlines():
        if RECEIPT in line:
            return json.loads(line)
    return None


def run(run_id: str) -> int:
    job = job_name(run_id)
    kubectl("create", "job", job, f"--from=cronjob/{CRONJOB}")
    # A run takes about 15 minutes (deadline 3 h); wait in bounded steps.
    while True:
        status = json.loads(kubectl("get", "job", job, "-o", "json")).get("status", {})
        if status.get("succeeded") or status.get("failed"):
            break
        subprocess.run(
            [*BASE, "wait", f"job/{job}", "--for=condition=Complete", "--timeout=8m"],
            capture_output=True,
        )
    found = receipt(kubectl("logs", f"job/{job}", "-c", "driver"))
    print(json.dumps(found, sort_keys=True) if found else "no receipt in the driver log")
    return 0 if status.get("succeeded") == 1 and found and found["result"] == "pass" else 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run").add_argument("id")
    args = parser.parse_args()
    sys.exit(run(args.id))


if __name__ == "__main__":
    main()
