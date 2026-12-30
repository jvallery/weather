#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""weather-pg restore drill from the B2 custody copy (weather#33, STD-DR-03/04).

One run, inside namespace weather, as the CronJob weather-pg-restore-drill (or a Job created from
it):

1. Refuses to start while the drill Cluster weather-pg-restore-drill-copy exists (one drill at a
   time; the name is fixed, and the Role grants get and delete on that name only).
2. Renders copy.yaml and creates that one-instance Cluster, which recovers to the end of the WAL
   the B2 custody copy holds through the Argo CD-managed, read-only ObjectStore
   weather-pg-restore-drill-reader (drill.yaml). The Cluster is owned by this Job, so a run that
   dies before its cleanup is collected with the Job.
3. Waits for the Cluster to be healthy (RTO: creation to healthy) and reads the time of the last
   replayed transaction from the recovery log (achieved RPO: drill start minus that time).
4. Compares station and recent telemetry counts, plus all editorial revisions, event
   revisions and films through the same cutoff, on the copy and a production standby.
   A margin excludes transactions still open at the restored point.
5. Deletes the copy and waits until its claims are gone; a failed run keeps it for inspection
   until the Job's TTL collects it.

It exits 0 only when the copy is healthy and out of recovery, pgvector matches, every count
matches, RPO and RTO are inside their limits and cleanup finished. Output is counts, times and
object names only, never a Secret value or row data. Standard library plus asyncpg (in weather-app).

  restore_drill.py --plan [--operation ID]   print the rendered manifest (no cluster access)
  restore_drill.py                           run (in the cluster, with the Job's ServiceAccount)
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import TypedDict

    class Counts(TypedDict, total=False):
        rows: dict[str, int]
        in_recovery: bool
        vector: str | None
        vector_default: str | None
        newest_rapid_wind: dt.datetime | None


HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "copy.yaml"
STORE = HERE / "drill.yaml"
COPY = "weather-pg-restore-drill-copy"
READER_STORE = "weather-pg-restore-drill-reader"
NAMESPACE = "weather"
LABEL = "weather.vallery.net/restore-drill"
SOURCE_TIER = "B2"
SOURCE_PATH = "s3://object-custody-vallery/object-custody/weather-pg-archive/cnpg"
READER_SECRET = "weather-custody-restore-reader"
JOB_PREFIX = "weather-pg-restore-drill-"
# The run id, a label value on the copy.
OPERATION = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,22}[a-z0-9])?")
HEALTHY = "Cluster in healthy state"
LAST_XACT = re.compile(
    r"last completed transaction was at log time "
    r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:.]+(?:[+-][0-9:]+)?)"
)
# Counted on both sides as weather_api. Windowed views count rows whose database-assigned
# inserted_at lies in (cutoff - 1 day, cutoff]; cutoff is the restored point less MARGIN.
WINDOWED = ("public_api.obs_st", "public_api.rapid_wind")
WHOLE = ("public_api.station",)
# History is sparse: compare every row up to the cutoff, including private/withdrawn rows.
# Revision timestamps are immutable; video created_at survives replacement/withdrawal and
# application roles cannot update it or delete videos. Current public views are unsuitable.
HISTORY = {
    "weather.editorial_revision": "recorded_at",
    "weather.weather_event_revision": "recorded_at",
    "weather.video": "created_at",
}
MARGIN = dt.timedelta(minutes=10)
WINDOW = dt.timedelta(days=1)
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
API = "https://kubernetes.default.svc"
CLUSTERS = "/apis/postgresql.cnpg.io/v1/namespaces/weather/clusters"


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def log(event: str, **fields: object) -> None:
    print(
        json.dumps({"event": event, "at": now().isoformat(), **fields}, sort_keys=True), flush=True
    )


def operation_from(job_name: str) -> str:
    """The drill id: the Job name less the CronJob prefix (cron runs end in their minute)."""
    operation = job_name.removeprefix(JOB_PREFIX)
    if not OPERATION.fullmatch(operation):
        raise ValueError("operation must be a 1-24 character DNS slug with alphanumeric ends")
    return operation


def manifest(operation: str, expires: str, owner: dict[str, object] | None) -> str:
    """copy.yaml rendered for this run: the Cluster weather-pg-restore-drill-copy."""
    if not OPERATION.fullmatch(operation):
        raise ValueError("operation must be a 1-24 character DNS slug with alphanumeric ends")
    dt.date.fromisoformat(expires)
    text = TEMPLATE.read_text()
    for key, value in {
        "__OPERATION__": operation,
        "__EXPIRES__": expires,
        # A JSON flow sequence is valid YAML.
        "__OWNER_REFERENCES__": json.dumps([owner] if owner else []),
    }.items():
        text = text.replace(key, value)
    if re.findall(r"(?m)^  name: (\S+)$", text) != [COPY]:
        raise ValueError("the drill creates only Cluster " + COPY)
    return text


def postgres_time(value: str) -> dt.datetime:
    """'2026-11-20 09:12:01.123456+00' (a PostgreSQL log time) as an aware datetime."""
    text = value.strip().replace(" ", "T")
    if re.search(r"[+-][0-9]{2}$", text):
        text += ":00"
    parsed = dt.datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def last_transaction(log_text: str) -> dt.datetime | None:
    found = LAST_XACT.findall(log_text)
    return postgres_time(found[-1]) if found else None


def compare(copy: dict[str, int], source: dict[str, int]) -> list[str]:
    problems = []
    for name in (*WHOLE, *WINDOWED, *HISTORY):
        if copy.get(name) is None or source.get(name) is None:
            problems.append(f"{name}: missing")
        elif copy[name] != source[name]:
            problems.append(f"{name}: copy {copy[name]} source {source[name]}")
    return problems


class Kube:
    """A minimal client for namespace weather, with the pod's ServiceAccount token."""

    def __init__(self) -> None:
        self.context = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))

    def request(
        self,
        method: str,
        path: str,
        body: str | dict[str, object] | None = None,
        query: dict[str, str] | None = None,
        content_type: str = "application/json",
        raw: bool = False,
        missing_ok: bool = False,
    ) -> Any:
        url = API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        if isinstance(body, dict):
            body = json.dumps(body)
        req = urllib.request.Request(
            url,
            data=body.encode() if body is not None else None,
            method=method,
            headers={
                "Authorization": "Bearer " + (SA_DIR / "token").read_text().strip(),
                "Accept": "application/json",
                "Content-Type": content_type,
            },
        )
        for delay in (2, 4, 8, 15, 30, None):
            try:
                with urllib.request.urlopen(req, context=self.context, timeout=60) as resp:
                    payload = resp.read()
                break
            except urllib.error.HTTPError as err:
                if err.code == 404 and missing_ok:
                    return None
                reason = (err.read() or b"")[:300].decode("utf-8", "replace")
                raise RuntimeError(f"{method} {path}: HTTP {err.code} {reason}") from None
            except urllib.error.URLError:
                # NetworkPolicy chains for a new pod settle asynchronously.
                if delay is None:
                    raise
                time.sleep(delay)
        if raw:
            return payload.decode("utf-8", "replace")
        return json.loads(payload) if payload else None


async def counts(dsn: dict[str, object], cutoff: dt.datetime) -> Counts:
    import asyncpg  # type: ignore[import-untyped]

    conn = await asyncpg.connect(**dsn, timeout=30)
    try:
        await conn.execute("SET default_transaction_read_only = on")
        found: Counts = {"rows": {}}
        for name in WHOLE:
            found["rows"][name] = await conn.fetchval(f"SELECT count(*) FROM {name}")
        for name in WINDOWED:
            found["rows"][name] = await conn.fetchval(
                f"SELECT count(*) FROM {name} WHERE inserted_at > $1 AND inserted_at <= $2",
                cutoff - WINDOW,
                cutoff,
            )
        found["in_recovery"] = await conn.fetchval("SELECT pg_is_in_recovery()")
        found["vector"] = await conn.fetchval(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        )
        found["vector_default"] = await conn.fetchval(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
        )
        found["newest_rapid_wind"] = await conn.fetchval(
            "SELECT max(inserted_at) FROM public_api.rapid_wind"
        )
        return found
    finally:
        await conn.close()


async def history_counts(
    dsn: dict[str, object], cutoff: dt.datetime, *, standby: bool
) -> dict[str, int]:
    """Read immutable-history counts in one read-only snapshot; refuse a primary source."""
    import asyncpg

    conn = await asyncpg.connect(**dsn, timeout=30, command_timeout=120)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            if standby and not await conn.fetchval("SELECT pg_is_in_recovery()"):
                raise RuntimeError("history comparison source is not a standby")
            return {
                name: await conn.fetchval(
                    f"SELECT count(*) FROM {name} WHERE {column} <= $1", cutoff
                )
                for name, column in HISTORY.items()
            }
    finally:
        await conn.close()


class Drill:
    def __init__(self) -> None:
        # Keep the default path compatible with an application-image rollback. An explicit
        # override requires the validated setting; never silently ignore it on an old image.
        self.source_host = "weather-pg-ro"
        if "DATABASE_HOST" in os.environ:
            from weather.db.connection import database_host

            self.source_host = database_host("weather-pg-ro")
        self.job_name = os.environ["JOB_NAME"]
        self.job_uid = os.environ["JOB_UID"]
        self.operation = operation_from(self.job_name)
        self.name = COPY
        self.recovery_timeout = int(os.environ.get("RECOVERY_TIMEOUT_SECONDS", "7200"))
        # Protection tier P1 for both; the alert thresholds are separate and wider.
        self.max_rpo = int(os.environ.get("MAX_RPO_SECONDS", "86400"))
        self.max_rto = int(os.environ.get("MAX_RTO_SECONDS", "86400"))
        self.kube = Kube()
        self.created_uid: str | None = None
        user = Path(os.environ["DATABASE_CREDENTIAL_DIRECTORY"])
        self.credentials = {
            "user": (user / "username").read_text().strip(),
            "password": (user / "password").read_text().strip(),
            "database": "weather",
            "port": 5432,
        }
        editor = Path(os.environ["EDITORIAL_CREDENTIAL_DIRECTORY"])
        self.editorial_credentials = {
            **self.credentials,
            "user": (editor / "username").read_text().strip(),
            "password": (editor / "password").read_text().strip(),
        }
        self.ca = str(user / "ca.crt")
        self.receipt: dict[str, Any] = {
            "source_tier": SOURCE_TIER,
            "source_path": SOURCE_PATH,
            "reader_store": READER_STORE,
            "reader_secret": READER_SECRET,
            "cluster": self.name,
            "job": self.job_name,
        }

    def get_copy(self) -> dict[str, Any] | None:
        copy: dict[str, Any] | None = self.kube.request(
            "GET", f"{CLUSTERS}/{COPY}", missing_ok=True
        )
        return copy

    def claims(self) -> list[str]:
        items = self.kube.request(
            "GET",
            "/api/v1/namespaces/weather/persistentvolumeclaims",
            query={"labelSelector": "cnpg.io/cluster=" + self.name},
        )
        return [i["metadata"]["name"] for i in items["items"]]

    def create(self) -> None:
        owner = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "name": self.job_name,
            "uid": self.job_uid,
            "blockOwnerDeletion": False,
            "controller": False,
        }
        expires = (now().date() + dt.timedelta(days=2)).isoformat()
        text = manifest(self.operation, expires, owner)
        made = self.kube.request("POST", CLUSTERS, body=text, content_type="application/yaml")
        self.created_uid = made["metadata"]["uid"]

    def recovery_log(self) -> str:
        """The log of the restore itself: the full-recovery Job's Pod up to CloudNativePG 1.30,
        from 1.31 the bootstrap-instance init container of the instance Pod."""
        pods = self.kube.request(
            "GET",
            "/api/v1/namespaces/weather/pods",
            query={"labelSelector": f"batch.kubernetes.io/job-name={self.name}-1-full-recovery"},
        )
        sources = [(pod["metadata"]["name"], "full-recovery") for pod in pods["items"]]
        text = ""
        for pod, container in sources or [(f"{self.name}-1", "bootstrap-instance")]:
            try:
                text += self.kube.request(
                    "GET",
                    f"/api/v1/namespaces/weather/pods/{pod}/log",
                    query={"container": container, "tailLines": "400"},
                    raw=True,
                )
            except RuntimeError:
                # Not there yet, or (up to 1.30) an instance Pod without that container.
                continue
        return text

    def wait_healthy(self) -> dt.datetime | None:
        deadline = time.monotonic() + self.recovery_timeout
        last, phase = None, None
        while time.monotonic() < deadline:
            last = last_transaction(self.recovery_log()) or last
            status = (self.get_copy() or {}).get("status", {})
            if status.get("phase") != phase:
                phase = status.get("phase")
                log("cluster_phase", phase=phase)
            if phase == HEALTHY and status.get("readyInstances") == 1:
                return last
            time.sleep(10)
        raise RuntimeError(f"no healthy copy within {self.recovery_timeout} s (phase {phase})")

    def copy_counts(self, dsn: dict[str, object], cutoff: dt.datetime) -> Counts:
        """counts() on the copy, retried: CloudNativePG 1.31 replaces the restored Pod once, just
        after the restore, to drop the plugin sidecar. Read-only, so safe to repeat."""
        deadline = time.monotonic() + 600
        while True:
            try:
                return asyncio.run(counts(dsn, cutoff))
            except Exception as err:
                if time.monotonic() > deadline:
                    raise
                log("copy_not_reachable", error=type(err).__name__)
                time.sleep(15)

    def delete(self) -> None:
        if self.created_uid is None:
            return
        # Only the copy this run created: the UID precondition refuses a replacement.
        self.kube.request(
            "DELETE",
            f"{CLUSTERS}/{COPY}",
            body={"preconditions": {"uid": self.created_uid}, "propagationPolicy": "Background"},
            missing_ok=True,
        )
        deadline = time.monotonic() + 600
        while self.claims() or self.get_copy():
            if time.monotonic() > deadline:
                raise RuntimeError("cleanup did not finish within 600 s")
            time.sleep(5)

    def run(self) -> bool:
        started = now()
        self.receipt["started_at"] = started.isoformat()
        self.receipt["max_rpo_seconds"] = self.max_rpo
        self.receipt["max_rto_seconds"] = self.max_rto
        ok = False
        try:
            self.receipt["step"] = "create copy"
            if self.get_copy():
                raise RuntimeError(f"{COPY} exists: another drill is running or was kept")
            created = now()
            self.create()
            log("created", cluster=self.name, source_tier=SOURCE_TIER)
            self.receipt["step"] = "recover copy"
            last = self.wait_healthy()
            healthy = now()
            self.receipt["ready"] = True
            self.receipt["rto_seconds"] = round((healthy - created).total_seconds())
            self.receipt["rto_within_target"] = self.receipt["rto_seconds"] <= self.max_rto
            copy_dsn = {**self.credentials, "host": self.name + "-rw", "ssl": "require"}
            tls = ssl.create_default_context(cafile=self.ca)
            source_dsn = {**self.credentials, "host": self.source_host, "ssl": tls}
            self.receipt["step"] = "read telemetry"
            # Fall back to the newest restored row when the recovery log was not readable.
            probe = self.copy_counts(copy_dsn, now())
            point = last or probe["newest_rapid_wind"]
            if point is None:
                raise RuntimeError("no restored point: no recovery log line and no rows")
            self.receipt["last_restored_transaction"] = point.isoformat()
            self.receipt["restored_point_source"] = "recovery-log" if last else "newest-row"
            self.receipt["rpo_seconds"] = round((started - point).total_seconds())
            self.receipt["rpo_within_target"] = self.receipt["rpo_seconds"] <= self.max_rpo
            self.receipt["last_transaction_before_healthy_seconds"] = round(
                (healthy - point).total_seconds()
            )
            cutoff = point - MARGIN
            self.receipt["window"] = [(cutoff - WINDOW).isoformat(), cutoff.isoformat()]
            self.receipt["history_cutoff"] = cutoff.isoformat()
            copy = self.copy_counts(copy_dsn, cutoff)
            source = asyncio.run(counts(source_dsn, cutoff))
            self.receipt["rows"] = {
                name: {"copy": copy["rows"].get(name), "source": source["rows"].get(name)}
                for name in (*WHOLE, *WINDOWED, *HISTORY)
            }
            self.receipt["step"] = "read restored history"
            copy["rows"].update(
                asyncio.run(
                    history_counts(
                        {**copy_dsn, **self.editorial_credentials}, cutoff, standby=False
                    )
                )
            )
            for name in HISTORY:
                self.receipt["rows"][name]["copy"] = copy["rows"][name]
            self.receipt["step"] = "read standby history"
            if not self.source_host.endswith("-ro"):
                raise RuntimeError("history comparison requires a read-only service")
            source["rows"].update(
                asyncio.run(
                    history_counts(
                        {**source_dsn, **self.editorial_credentials}, cutoff, standby=True
                    )
                )
            )
            for name in HISTORY:
                self.receipt["rows"][name]["source"] = source["rows"][name]
            self.receipt["step"] = "compare counts"
            problems = compare(copy["rows"], source["rows"])
            self.receipt["rows_match"] = not problems
            self.receipt["copy_in_recovery"] = copy["in_recovery"]
            self.receipt["vector"] = copy["vector"]
            self.receipt["vector_default"] = copy["vector_default"]
            vector_matches = bool(copy["vector_default"]) and (
                copy["vector"] == copy["vector_default"]
            )
            self.receipt["vector_matches"] = vector_matches
            for problem in problems:
                log("row_count_mismatch", detail=problem)
            ok = (
                not problems
                and not copy["in_recovery"]
                and vector_matches
                and self.receipt["rpo_within_target"]
                and self.receipt["rto_within_target"]
            )
        except Exception as err:  # report; the Job fails below
            self.receipt["error"] = type(err).__name__
            log("drill_error", step=self.receipt["step"], error=type(err).__name__)
        finally:
            if ok:
                try:
                    self.receipt["step"] = "cleanup copy"
                    self.delete()
                    self.receipt["cleanup"] = "removed"
                except Exception as err:
                    self.receipt["error"] = type(err).__name__
                    log("cleanup_error", error=type(err).__name__)
                    ok = False
            else:
                # Kept for inspection; the Job's TTL deletes the Job and, through the owner
                # references, the copy.
                self.receipt["cleanup"] = "kept for inspection until the Job TTL"
            self.receipt["finished_at"] = now().isoformat()
            self.receipt["result"] = "pass" if ok else "fail"
            print("weather_pg_restore_drill_receipt " + json.dumps(self.receipt, sort_keys=True))
        return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plan", action="store_true", help="print the rendered manifest only")
    parser.add_argument("--operation", default="plan")
    args = parser.parse_args()
    if args.plan:
        expires = (now().date() + dt.timedelta(days=2)).isoformat()
        print(manifest(args.operation, expires, None), end="")
        return 0
    return 0 if Drill().run() else 1


if __name__ == "__main__":
    sys.exit(main())
