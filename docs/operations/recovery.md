# Media recovery

This page covers restoring weather media from its offsite custody copy, and the
recovery times measured when it was done (#77). The current database recovery
contract is in [database.md](database.md). [Weather#33](https://github.com/jvallery/weather/issues/33)
tracks the isolated offsite-only database restore.

## What can be restored, and from where

| Data | Production store | Offsite custody | Restore reader |
|---|---|---|---|
| `weather-media` objects (video, poster, keogram, still, sidecar) | Garage bucket `weather-media` | B2 `object-custody-vallery`, prefix `object-custody/weather-media/` | Secret `weather-custody-restore-reader` (storage-infra; readFiles only, no listFiles) |
| `weather-originals` hourly originals | Garage bucket `weather-originals` | B2 `object-custody-vallery`, prefix `object-custody/weather-originals/` | same |
| Catalog rows (`weather.media_asset`) | CNPG `weather-pg` | B2 `object-custody-vallery`, prefix `object-custody/weather-pg-archive/` (the custody copy of the Barman archive, base + WAL; the weather-pg drill's source) | Secret `weather-custody-restore-reader` |

The custody reader is used where it already lives, in namespace `weather`. It is
never copied. Because it cannot list, B2 answers a HEAD for a key it does not
hold with 403, not 404. The drill treats a 403 as "absent" only for keys newer
than the newest key of the same bucket that custody does hold. Any other 403 fails the
drill.

## Drill procedure

The drill is the weekly CronJob `weather-media-restore-drill` (Wednesdays 11:40 UTC,
the day after the weather-pg drill, so one drill runs at a time). Its manifest is
`deploy/acceptance/restore/media-drill.yaml` and its scripts are in
`deploy/acceptance/restore/media-drill/`; `deploy/k8s` renders both, so Argo CD keeps
them. Each run is one Job with one attempt, a three-hour deadline and a one-hour TTL.
Every drill resource (catalog copy, Garage, keys) lives in the pod's own volumes and
goes with it. The standing NetworkPolicy `weather-media-restore-drill` selects only
drill pods: no ingress, egress DNS plus 443 to non-RFC1918 addresses only. The pod has
no Service account token, no Service and no route. It writes nothing to production
databases, PVCs or buckets. Its first init container, `policy-ready` (weather#351), holds
the pod until that policy is in force, as for the weather-pg drill
([database.md](database.md#restore-drill), step 0).

1. `catalog-init` picks the drill day: seven days before today in America/Denver
   (`DRILL_LAG_DAYS`), so the day is complete in custody. It restores the newest
   `weather-pg` base from the custody copy of the archive into a pod-local Postgres,
   replays WAL and promotes. It lists the RPO candidates, then scopes every
   `media_asset` row outside the drill day to `unavailable`.
2. `garage` (a sidecar) starts an isolated pod-local Garage, the drill target, with the
   production bucket names and fresh drill-only keys. `catalog`, `api` and `web` are
   sidecars too, so the Job ends with the driver.
3. `driver`, the positive pass: copies every catalog object of the day from B2 custody
   into the drill Garage and checks each object's SHA-256 and size against its row.
4. `driver`, the negative test: deletes the smallest restored still from the drill
   Garage, runs `weather reconcile-objects` for both buckets, and requires the set of
   rows marked `unavailable` to be exactly that still.
5. `api` and `web` run at the production digests. `web` uses its in-cluster fixture
   mode (`WEATHER_CI_IN_CLUSTER=1`), which admits Host `localhost` and upstream
   `http://localhost:8000` in place of `weather.vallery.net` and `http://api`.
   Rendering is unchanged. Over the pod's loopback the driver fetches the day page
   (expects media links and the unavailable state), the restored still (expects 200),
   the deleted still (expects 404) and an original's ID (expects 404, so originals stay
   private after restore).
6. The driver prints one `weather_media_drill_receipt` line and exits 0 only on a
   pass, so a failed drill fails the Job and the generic `KubeCronJobSuccessStale`
   alert fires when no run has passed for two intervals.

The run id is the Job's name. One run now, which waits and prints the receipt:

```sh
python3 scripts/media_restore_drill.py run <id>   # Job weather-media-restore-drill-<id>
```

A drill reserves about 36 GiB of ephemeral storage and takes about 15 minutes.

**RTO** (`rto_seconds`) runs from the driver's start (catalog copy ready) to the
first rendered day page; `rto_with_catalog_seconds` counts from the start of the
catalog restore. **RPO** is the drill start minus the creation time of the newest
catalog object that custody holds. The two buckets are judged separately, because
custody copies them one after the other; the drill reports the larger RPO. The
candidates are the newest 40 rows of the restored catalog plus each bucket's newest
of every hour for 21 days. A positive control (HEAD on a key just copied) must succeed.

## Recorded drills

### 2026-11-28 (run `weather-media-restore-drill-proof-1`), PASS

The first run of the scheduled drill: a Job created from the CronJob.

| Field | Value |
|---|---|
| Date | 2026-11-28, catalog restore started 15:23:49Z, copy started 15:24:57Z, page rendered 15:32:03Z, Job complete 15:32:38Z |
| Revision | `1bc4cf6837ff4cb5bc7df9bcda28ebf83d5c45c7` (`main`, #342) |
| Digests | api and driver `weather-app@sha256:78c17c15…`; web `weather-web@sha256:9b0a7820…`; catalog `postgresql:16.16-system-trixie@sha256:d7289505…`; Garage `garage-runtime-deadline@sha256:f54c84df…` |
| Source tier | B2 (`object-custody-vallery` for objects; the custody copy of `weather-pg-archive`, base `20261128T073424`, replayed to 2026-11-28T07:36:41Z, for the catalog) |
| Day | 2026-11-21 (seven days back, picked by the run): 588 available catalog rows (19259 rows on other days scoped out) |
| Positive pass | `weather-media` 516 of 516 copied (4.28 GB); `weather-originals` 72 of 72 copied (116 MB). Missing from custody: 0. SHA-256 mismatches: 0 |
| Negative test | One still deleted from the drill Garage. Reconcile: `weather-media` 516 checked, 515 present, 1 missing marked `unavailable` (exactly the deleted still); `weather-originals` 72 present. Rows marked `unavailable` in the day: 1, expected 1 |
| Probes | day page 200 (198739 bytes, with media links and the unavailable state); restored still 200; deleted still 404; original ID 404 |
| RTO (measured) | 426 s from the driver's start to the rendered day page (copy 385 s for 4.40 GB); 494 s counted from the start of the catalog restore |
| RPO (achieved) | 30161 s (8.4 h). The newest catalog object, from 2026-11-28T07:02:16Z, is in custody, with no newer catalog object missing; 532 older candidates checked, 0 403s on expected-present keys. The catalog itself recovers to 07:36:41Z, the end of the base backup in custody |
| Cleanup | Nothing outside the pod: `kubectl get pods,pvc,secret,configmap -l weather.vallery.net/restore-drill` in `weather` shows only the finished pod, which the Job's one-hour TTL removes |

### 2026-11-17 (operation `20261117k`), PASS

| Field | Value |
|---|---|
| Date | 2026-11-17, copy started 06:49:36Z, page rendered 06:59:25Z |
| Revision | `f1bdd2aab0ff8a567d342aebbcafd1c682188047` (branch `w5c/wx77-media-drill`) |
| Digests | api and driver `weather-app@sha256:44c3c174…`; web `weather-web@sha256:084d8a36…`; catalog `postgresql:16.16-system-trixie@sha256:d7289505…`; Garage `garage-runtime-deadline@sha256:f54c84df…` |
| Source tier | B2 (`object-custody-vallery` for objects; `weather-db-vallery` base `20261031T091501` for the catalog, replayed to 2026-10-31T11:19:41Z) |
| Day | 2026-10-29: 588 available catalog rows (2898 rows on other days scoped out) |
| Objects | `weather-media` 516 rows: 515 copied, 1 withheld (3.36 GB). `weather-originals` 72 copied (114 MB). Missing from custody: 0. SHA-256 mismatches: 0 |
| Reconcile | `weather-media`: 516 checked, 515 present, 1 missing marked `unavailable` (exactly the withheld still). `weather-originals`: 72 present |
| Probes | day page 200 (199533 bytes, with media links and the unavailable state); restored still 200; withheld still 404; original ID 404 |
| RTO (measured) | 590 s (copy 520 s for 3.47 GB) |
| RPO (achieved) | 53142 s (14.8 h). The newest custody object is from 2026-11-16T16:03:53Z, and 52 newer production keys are not yet in custody. 488 older keys were checked, with 0 403s on expected-present keys |
| Cleanup | `kubectl get all,pvc,pv,secret,networkpolicy,configmap -l weather.vallery.net/restore-drill=20261117k` in `weather` returns nothing. The drill Garage was pod-local and is gone |

No RTO or RPO target has been set for weather media. The values above are
measured results, and a future media target remains a proposal. At the time
of this drill, the catalog base from the historical B2 store was older
than the copied media. The recorded catalog recovery point was October 31, 2026,
and the measured media RPO was 14.8 hours. Weather#33 tracks the separate
offsite-only database proof against the current recovery contract.

Earlier attempts that day (operations `a` to `j`) failed closed and were torn
down by UID. Each found a drill-harness defect, fixed in the commits on this
branch. None found a restore defect.
