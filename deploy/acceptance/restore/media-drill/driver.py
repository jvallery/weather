# SPDX-License-Identifier: MIT
"""weather#77 media drill driver (the main container of the CronJob weather-media-restore-drill).

Runs in the production weather-app image, in the drill pod, after catalog-init has restored the
catalog copy from custody and picked the drill day (/work/drill-day). One run:

1. Positive pass: copies every catalog object of the day for weather-media and weather-originals
   from B2 custody (object-custody-vallery/object-custody/<bucket>/<key>, reader
   weather-custody-restore-reader referenced in place) into the pod's own Garage and verifies
   every SHA-256 and size against the catalog copy.
2. Negative test: deletes one restored still from the drill Garage, runs
   `weather reconcile-objects` for both buckets and requires the rows marked unavailable to be
   exactly that still (plus any object custody lacks, which already fails the drill).
3. Measures the achieved media RPO on a sample (the age of the oldest sampled catalog object that
   custody lacks when it is asked; an object outside the sample is not looked for), holds
   RPO and RTO against their limits (MAX_RPO_SECONDS, MAX_RTO_SECONDS) and probes the
   restored api and web over the pod's loopback: the day page renders with media, the restored
   still is served, the deleted still and an original are not.

Prints metadata only (counts, bytes, content-hash keys, timings) and never a credential. Exits 0
only on a pass, so the Job and the CronJob's last success record the verdict.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from weather.publish.objects import ObjectStore

WORK = Path("/work")
B2 = "https://s3.us-west-000.backblazeb2.com"
INDAY = "(created_at AT TIME ZONE 'America/Denver')::date = CAST(:day AS date)"
BUCKETS = ("weather-media", "weather-originals")
API = "http://127.0.0.1:8000"
WEB = "http://localhost:3000"


def log(**fields: object) -> None:
    print(json.dumps(fields, sort_keys=True), flush=True)


def probes_ok(p: dict[str, int]) -> bool:
    """The restored site serves the day: media links, the unavailable state of the deleted
    still, the restored still; the deleted still and an original are not served."""
    return (
        p.get("day_page_status") == 200
        and bool(p.get("day_page_has_media"))
        and bool(p.get("day_page_mentions_unavailable"))
        and p.get("media_restored_still_status") == 200
        and p.get("media_deleted_status") == 404
        and p.get("media_original_status") == 404
    )


def verdict(
    tally: dict[str, dict[str, int]],
    mismatches: list[str],
    custody_missing: list[str],
    deleted: object | None,
    exact: bool,
    reconcile: dict[str, dict[str, Any]],
    rpo_ok: bool,
    targets_met: bool,
    probes: dict[str, int],
) -> bool:
    """Pass only when the positive pass copied every object of both buckets, the negative test
    marked exactly the deleted still, the RPO read is clean, RPO and RTO are inside their
    limits and the restored site serves."""
    return (
        set(tally) == set(BUCKETS)
        and all(t["catalog_rows"] > 0 and t["copied"] == t["catalog_rows"] for t in tally.values())
        and not mismatches
        and not custody_missing
        and deleted is not None
        and exact
        and all(v["rc"] == 0 for v in reconcile.values())
        and rpo_ok
        and targets_met
        and probes_ok(probes)
    )


def rpo_read(
    candidates: list[dict[str, Any]],
    states: list[str],
    start: float,
    replay_epoch: int,
    control_ok: bool,
    control_failure: str | None = None,
) -> tuple[dict[str, object], list[str]]:
    """Achieved RPO from HEADs of the candidates (newest first) in custody.

    A 403 does not prove absence. For RPO, a 403 counts as absent ONLY for keys newer than the
    newest key of the same bucket that custody does hold (expected not yet copied). Each bucket
    is judged on its own because custody copies them one after the other, so one can be current
    to a later hour than the other without a gap in either. A 403 on an expected-present key,
    a failed positive control, or a bucket with no present key fails the read:
    a permission regression must never read as clean.

    The candidates are a sample (catalog-init.sh): an absent object that is not one of them, such
    as a gap in the middle of an hour, is not seen here.

    A bucket's achieved RPO is the age of the oldest object custody lacks: the first catalog row
    after the newest present key (at most an hour early, the candidates' resolution), or an
    older key that is absent for certain (404). When custody lacks nothing, it is the age of the
    catalog's own recovery point, because the copy is complete up to there: a bucket in which
    nothing was recorded for a day is quiet, not late. The achieved RPO of the drill is that of
    the bucket that trails further.
    """
    failures = []
    if not control_ok:
        failures.append(control_failure or "positive control key not visible in custody")
    buckets = {}
    for bucket in BUCKETS:
        own = [(c, s) for c, s in zip(candidates, states, strict=True) if c["bucket"] == bucket]
        # Rows of one transaction share a time; an absent one is then not older than a present one.
        own.sort(key=lambda row: (-row[0]["created_epoch"], row[1] == "present"))
        own_states = [s for _, s in own]
        if "present" not in own_states:
            failures.append(
                f"{bucket}: no RPO candidate present in custody; 403s cannot be classified"
            )
            continue
        newest = own_states.index("present")
        late_403 = [c["object_key"] for c, s in own[newest + 1 :] if s == "403"]
        if late_403:
            failures.append(
                f"{bucket}: 403 on {len(late_403)} expected-present key(s): "
                + ", ".join(late_403[:5])
            )
        newer = own_states[:newest]
        missing = [c["created_epoch"] for c, s in own[newest + 1 :] if s == "404"]
        if newer:
            missing += [c["created_epoch"] for c, _ in own[:newest]]
            if own[newest][0]["next_created_epoch"]:
                missing.append(own[newest][0]["next_created_epoch"])
        if not missing and not replay_epoch:
            failures.append(f"{bucket}: the catalog's recovery point is unknown")
            continue
        buckets[bucket] = {
            "newest_present_created_epoch": own[newest][0]["created_epoch"],
            "oldest_missing_created_epoch": min(missing, default=None),
            "achieved_rpo_seconds": round(start - min(missing, default=replay_epoch)),
            "newer_catalog_objects_not_yet_in_custody": newest,
            "newer_absent_by_status": {k: newer.count(k) for k in ("403", "404") if k in newer},
            "older_candidates_checked": len(own) - newest - 1,
        }
    achieved = [b["achieved_rpo_seconds"] for b in buckets.values()]
    rpo = {
        "achieved_rpo_seconds": max(achieved) if len(achieved) == len(BUCKETS) else None,
        "buckets": buckets,
        "positive_control_present": control_ok,
    }
    return rpo, failures


def rpo_within(rpo: dict[str, Any], failures: list[str], limit: int) -> bool | None:
    """False when a bucket that was read is too old, None when the age could not be read."""
    if any(b["achieved_rpo_seconds"] > limit for b in rpo["buckets"].values()):
        return False
    return None if failures else True


DRILL_GARAGE = "http://127.0.0.1:3900"


async def drill_delete(store: ObjectStore, key: str) -> None:
    """The negative test's only delete: refused unless the store is the pod's own Garage on
    loopback and the drill's weather-media bucket, so it can never reach a production store."""
    if getattr(store, "_origin", None) != DRILL_GARAGE or store.bucket != "weather-media":
        raise RuntimeError("refusing to delete outside the drill Garage")
    await store.delete(key)


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except OSError:
        return 0, b""


def probe(day: str, ids: dict[str, str | None], deadline: float) -> tuple[dict[str, int], float]:
    """Wait for the restored web to render the day page, then probe the three media ids."""
    status, body = 0, b""
    while time.time() < deadline:
        status, body = get(f"{WEB}/day/{day}")
        if status == 200:
            break
        time.sleep(5)
    rendered = time.time()
    page = body.decode(errors="replace")
    result = {
        "day_page_status": status,
        "day_page_bytes": len(body),
        "day_page_has_media": "/media/" in page,
        "day_page_mentions_unavailable": "unavailable" in page.lower(),
    }
    for label, asset in ids.items():
        if asset:
            result[f"media_{label}_status"] = get(f"{API}/media/{asset}")[0]
    return result, rendered


async def fetch(custody: ObjectStore, key: str, size: int, target: Path) -> str | None:
    """Stream one custody object; only 404/416 mean missing, while 403 propagates to the caller."""
    from weather.publish.objects import StoreError

    digest = hashlib.sha256()
    try:
        span = await custody.open_span(key, 0, size - 1, size)
    except StoreError as error:
        if error.status in (404, 416):
            return None
        raise
    try:
        with target.open("wb") as handle:
            async for chunk in span.chunks(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
    finally:
        await span.aclose()
    return digest.hexdigest()


async def main() -> int:
    from sqlalchemy import text
    from weather.db.connection import create_database_engine, wait_for_database
    from weather.publish.objects import ObjectStore, StoreError

    start = time.time()
    max_rpo = int(os.environ.get("MAX_RPO_SECONDS", "86400"))
    max_rto = int(os.environ.get("MAX_RTO_SECONDS", "86400"))
    run = os.environ.get("JOB_NAME", "")
    day = (WORK / "drill-day").read_text().strip()
    day_date = datetime.date.fromisoformat(day)  # asyncpg binds a date, not a string
    catalog = json.loads((WORK / "catalog.json").read_text())
    while not Path("/gdata/ready").exists():
        await asyncio.sleep(2)
    os.environ["DATABASE_CREDENTIAL_DIRECTORY"] = "/keys/db-weather_worker"
    engine = create_database_engine()
    await wait_for_database(engine, timeout=7200)
    async with engine.connect() as connection:
        rows = (
            await connection.execute(
                text(f"""SELECT id, bucket, class, object_key, sha256, bytes, content_type
                         FROM weather.media_asset WHERE state='available' AND {INDAY}
                         ORDER BY bucket, class, bytes, id"""),
                {"day": day_date},
            )
        ).all()
    custody = ObjectStore(
        endpoint=B2,
        bucket="object-custody-vallery",
        region=os.environ["CUSTODY_REGION"],
        access_key=os.environ["CUSTODY_ACCESS_KEY_ID"],
        secret_key=os.environ["CUSTODY_SECRET_ACCESS_KEY"],
    )
    os.environ.update(GARAGE_ENDPOINT=DRILL_GARAGE, GARAGE_CREDENTIAL_DIRECTORY="/keys/garage")
    drill = {b: ObjectStore.from_environment(b) for b in BUCKETS}

    # 1. Positive pass: every object of the day.
    tally: dict[str, dict[str, int]] = {}
    mismatches: list[str] = []
    custody_missing: list[str] = []
    custody_denied: list[str] = []
    custody_read_failures: list[dict[str, object]] = []
    lost: set[str] = set()  # ids of rows not restored
    copy_start = time.time()
    tmp = WORK / "object.tmp"
    for row in rows:
        t = tally.setdefault(
            row.bucket,
            {
                "catalog_rows": 0,
                "copied": 0,
                "bytes": 0,
                "custody_missing": 0,
                "custody_missing_or_not_allowed": 0,
                "sha256_mismatch": 0,
            },
        )
        t["catalog_rows"] += 1
        try:
            got = await fetch(
                custody, f"object-custody/{row.bucket}/{row.object_key}", int(row.bytes), tmp
            )
        except StoreError as error:
            if error.status != 403:
                raise
            # Unlike newer RPO candidates, every selected day's object must be readable.
            t["custody_missing_or_not_allowed"] += 1
            custody_denied.append(str(row.id))
            custody_read_failures.append(
                {
                    "bucket": row.bucket,
                    "object_key": row.object_key,
                    "status": error.status,
                    "reason": "missing or not allowed",
                }
            )
            lost.add(str(row.id))
            continue
        if got is None:
            t["custody_missing"] += 1
            custody_missing.append(str(row.id))
            lost.add(str(row.id))
            continue
        if got != row.sha256 or tmp.stat().st_size != int(row.bytes):
            t["sha256_mismatch"] += 1
            mismatches.append(f"{row.bucket}/{row.object_key}")
            lost.add(str(row.id))
            continue
        await drill[row.bucket].put(
            row.object_key,
            sha256=row.sha256,
            size=int(row.bytes),
            content_type=row.content_type,
            path=tmp,
        )
        t["copied"] += 1
        t["bytes"] += int(row.bytes)
    tmp.unlink(missing_ok=True)
    copy_end = time.time()
    log(
        event="weather_drill_copy",
        run=run,
        day=day,
        buckets=tally,
        sha256_mismatches=len(mismatches),
        mismatched_keys=mismatches[:20],
        custody_missing=len(custody_missing),
        custody_read_failures=custody_read_failures[:20],
        copy_seconds=round(copy_end - copy_start),
    )

    # 2. Negative test: delete the smallest restored still, then reconcile.
    stills = [
        r for r in rows if r.bucket == "weather-media" and r[2] == "still" and str(r.id) not in lost
    ]
    deleted = stills[0] if stills else None
    if deleted is not None:
        await drill_delete(drill["weather-media"], deleted.object_key)
        if await drill["weather-media"].head(deleted.object_key) is not None:
            deleted = None
    log(event="weather_drill_delete", run=run, deleted=deleted.object_key if deleted else None)
    reconcile = {}
    for bucket in BUCKETS:
        result = subprocess.run(
            ["weather", "reconcile-objects", "--bucket", bucket, "--rate", "200"],
            env={**os.environ},
            capture_output=True,
            text=True,
            timeout=1800,
        )
        line = (result.stdout.strip().splitlines() or ["{}"])[-1]
        reconcile[bucket] = {
            "rc": result.returncode,
            "counts": json.loads(line) if line.startswith("{") else {},
        }
    async with engine.connect() as connection:
        marked = {
            str(r.id)
            for r in (
                await connection.execute(
                    text(
                        f"SELECT id FROM weather.media_asset WHERE state='unavailable' AND {INDAY}"
                    ),
                    {"day": day_date},
                )
            ).all()
        }
    expected = (
        set(custody_missing) | set(custody_denied) | ({str(deleted.id)} if deleted else set())
    )
    exact = marked == expected
    log(
        event="weather_drill_reconcile",
        run=run,
        reconcile=reconcile,
        marked_unavailable=len(marked),
        marked_unavailable_exactly_deleted=(
            exact and deleted is not None and not custody_missing and not custody_denied
        ),
    )

    # 3. Achieved RPO against the catalog candidates catalog-init listed.
    candidates = json.loads((WORK / "rpo-candidates.json").read_text())
    control = next((r for r in rows if str(r.id) not in lost), None)
    control_ok, control_failure = False, None
    if control is not None:
        try:
            control_ok = (
                await custody.head(f"object-custody/{control.bucket}/{control.object_key}")
                is not None
            )
        except StoreError as err:
            control_failure = f"positive control HEAD failed ({err.status})"
    states: list[str] = []
    read_start = time.time()
    for c in candidates:
        try:
            info = await custody.head(f"object-custody/{c['bucket']}/{c['object_key']}")
            states.append("present" if info is not None else "404")
        except StoreError as err:
            if err.status != 403:
                raise
            states.append("403")
    rpo, rpo_failures = rpo_read(
        candidates, states, start, catalog["replay_epoch"], control_ok, control_failure
    )
    # What this was: a sample, read over some minutes that begin after the drill's start. An object
    # that reached custody meanwhile counts as present.
    rpo["measured"] = {
        "scope": "sample",
        "candidates_checked": len(candidates),
        "custody_read_start_epoch": round(read_start),
        "custody_read_end_epoch": round(time.time()),
    }
    rpo_ok = not rpo_failures
    rpo_within_target = rpo_within(rpo, rpo_failures, max_rpo)
    await custody.aclose()
    for store in drill.values():
        await store.aclose()
    await engine.dispose()

    # 4. The restored site.
    ids = {
        "restored_still": next((str(r.id) for r in stills[1:]), None),
        "deleted": str(deleted.id) if deleted else None,
        "original": next((str(r.id) for r in rows if r.bucket == "weather-originals"), None),
    }
    probes, rendered = probe(day, ids, time.time() + 600)
    # The whole restore counts against the limit, from the start of the catalog restore.
    rto_with_catalog = round(rendered - catalog["start_epoch"])
    rto_within_target = rto_with_catalog <= max_rto
    ok = verdict(
        tally,
        mismatches,
        custody_missing,
        deleted,
        exact,
        reconcile,
        rpo_ok,
        rpo_within_target is True and rto_within_target,
        probes,
    )
    receipt = {
        "event": "weather_media_drill_receipt",
        "result": "pass" if ok else "fail",
        "run": run,
        "source_tier": "b2",
        "day": day,
        "catalog": catalog,
        "start_epoch": round(start),
        "copy_start_epoch": round(copy_start),
        "copy_end_epoch": round(copy_end),
        "rendered_epoch": round(rendered),
        # From the driver's start (catalog copy ready) to the first rendered day page.
        "rto_seconds": round(rendered - start),
        # The same, counted from the start of the catalog restore.
        "rto_with_catalog_seconds": rto_with_catalog,
        "max_rto_seconds": max_rto,
        "rto_within_target": rto_within_target,
        "buckets": tally,
        "sha256_mismatches": len(mismatches),
        "mismatched_keys": mismatches[:20],
        "custody_missing": len(custody_missing),
        "custody_missing_or_not_allowed": len(custody_denied),
        "custody_read_failures": custody_read_failures[:20],
        "deleted": deleted.object_key if deleted else None,
        "reconcile": reconcile,
        "marked_unavailable_exactly_expected": exact,
        "marked_unavailable": len(marked),
        "expected_unavailable": len(expected),
        "rpo": rpo,
        "rpo_ok": rpo_ok,
        "rpo_failures": rpo_failures,
        "max_rpo_seconds": max_rpo,
        "rpo_within_target": rpo_within_target,
        "probes": probes,
    }
    log(**receipt)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
