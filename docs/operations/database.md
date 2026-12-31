# Weather database operations

`weather-pg` is live in `weather` (commissioned 2026-10-24, #6). Argo
Application `weather` renders `deploy/k8s/database/`. The Cluster and
ObjectStore carry `Prune=false,Delete=false`. **Never delete the Cluster, its
PVCs or the namespace to redeploy.**

Names in angle brackets stand for values kept outside this repository; see [private names](../runbooks/README.md#private-names).

## Topology and identities

- Three instances on `<database-storage-class>` (20Gi each), with required
  anti-affinity on `topology.vallery.net/proxmox-host` and control-plane nodes
  excluded. The first commissioning used `<database-commissioning-host-a>`,
  `<database-commissioning-host-b>` and `<database-commissioning-host-c>`. A soft spread over
  `vallery.net/power-circuit` keeps them on different power circuits when it can (#434).
  Quorum sync `ANY 1` with `synchronous_commit=on`.
- Requests 1 CPU/1Gi and limits 4 CPU/2Gi per instance, plus the Barman sidecar
  (100m/128Mi, limit 1/512Mi). The CPU burst allowance keeps the bounded concurrent
  API aggregate reads from starving ordinary reads on the primary. Recheck node
  capacity, namespace quota and actual
  SQL/HTTP latency before changing these bounds.
- Image: the `linux/amd64` build of upstream `ghcr.io/cloudnative-pg/postgresql:16.16-<build>-standard-trixie`,
  from the shared upstream copy `jvallery/mirror-ghcr-io-cloudnative-pg-postgresql`, pinned as
  `:16.16-<build>-standard-trixie-<first 12 digits of the digest>@sha256:…` with
  `imagePullSecrets: zot-origin-cluster-pull` in `cluster.yaml`, the restore-drill copy and the
  acceptance role-logins check. The maintainer adds a newer build to that copy; then repin all three in
  one pull request. A new name or digest rolls the database, so take an on-demand backup first. The older
  copy `jvallery/weather-cnpg-postgresql` (`mirrors.txt`, #335) holds the same digest and stays as the rollback.
  CNPG admission rejects a digest-only `imageName`. The image ships pgvector 1.0.0; the
  installed extension stays at its created version until `ALTER EXTENSION vector UPDATE`.
- Database `weather` is owned by `weather_migrator`. Managed login roles are
  `weather_ingest`, `weather_worker`, `weather_api` (40-connection limit) and
  `weather_editor`. None is superuser, createdb or createrole, and superuser
  access is disabled. Passwords live in `weather-pg-<role>` Secrets
  (`<private-weather-bundle>`); never print them or put them in a URI.
- Logging is terse, with no statement or parameter logging, so private packet
  identifiers never reach PostgreSQL logs. Don't enable verbose logging on
  production.
- Clients carry `weather.vallery.net/database-role=<role>` and connect to
  `weather-pg-rw:5432` with `sslmode=verify-full` and the `weather-pg-ca` CA.
  kube-router programs a new pod's NetworkPolicy rules a few seconds after
  start, so **every client must retry its first connection** (bounded).
- Argo compares the Cluster server-side (`compare-options:
  ServerSideDiff=true`); the client-side diff reports a perpetual OutOfSync.

Role check: render `deploy/acceptance/restore/role-logins.yaml` with a unique
operation and future expiry, apply it, read the Job log (role names and
privilege booleans only), then delete the Job.

## Database egress

The instance policy in `deploy/k8s/database/network-policies.yaml` allows DNS,
selected database peers, the current archive's S3 endpoint and the Kubernetes
API endpoint port. It does not allow general outbound HTTPS on TCP 443. The
API Service's 443 is translated to 6443 before policy enforcement; verify that
behaviour again when changing the cluster's networking implementation.

TCP 6443 remains a port-only exception: native NetworkPolicy cannot select the
non-Pod API endpoints by Service or node, and private endpoint addresses are not
published here. This still allows arbitrary destinations on 6443. Kubernetes
RBAC does not close that network path. The restore drill has separate policies
and retains HTTPS access to its off-site recovery source.

Before changing this rule, rehearse fresh API connections, instance-manager
restart and failover in a disposable cluster with the same plugin sidecar.
After deployment, verify a fresh connection from an instance to a known reachable
external TCP 443 endpoint is denied. Check `ContinuousArchiving`, observe a newly
archived WAL segment, complete an
on-demand base backup, and verify all instances and synchronous replication.
Complete recovery verification with the next weekly restore drill or one on-demand
drill. Watch `WeatherDbWalArchiveStale`
and `WeatherDbBaseBackupStale`; revert the policy change immediately if archiving
or instance management breaks.

## CPU saturation and read latency

Compare the primary's CPU usage with its CFS throttled-period ratio and read-only
`pg_stat_activity` wait/age summaries. A Ready three-instance cluster proves
availability, not query latency. Check the running app digest as well as Argo's
source revision: the aggregate `work_mem` fix must be in the built app image.
Never log query parameters or enable statement logging to investigate latency.

Each PostgreSQL instance has a 4-CPU cap and a 1-CPU request, excluding its
sidecar. The namespace has no CPU-limit quota; `guardrails.yaml` bounds CPU
requests instead. Check the current [capacity envelope](deploy.md#capacity-envelope),
live quota usage and worker capacity before admitting a drill.

A Cluster resource change makes CNPG roll its instances, ending with a switchover
of the primary under the configured `primaryUpdateMethod`. Before merging one, take
a fresh on-demand Backup and check that both standbys are healthy, replication is
synchronous and WAL is archiving; never delete a Cluster or PVC. After the change
is live, verify actual pod limits, replication and archive health, and ordinary
and aggregate HTTP requests. Revert the source CPU cap if the change causes harm;
do not bypass admission or alert rules.

## Backups and WAL

- **One current backup path (weather#33, weather#334).** The Barman Cloud plugin
  writes WAL (`archive_timeout=300s`) and the daily base backup (09:15 UTC, on a
  standby) to ObjectStore `weather-pg-archive` (bucket `<nas-backup-bucket>` on the
  NAS-backed Garage, `retentionPolicy: 7d`; see "WAL archive" below).
  The declared PITR window is **7 days** (`recovery.pitr_window_days` in
  `ConfigMap/weather-database-policy`). A restore from the offsite copy must lose at
  most **24 h** (`recovery.drill_rpo_target_hours`) and take at most **24 h**
  (`recovery.drill_rto_target_hours`); the weekly restore drill fails above either.
  The alert thresholds below are separate: they watch the copies, not a restore.
- **Two copies.** The estate's rule is two backup copies, one on the NAS and one
  in Backblaze B2, and no backup on a Longhorn volume or on `garage-k3s` (which
  runs on Longhorn). The archive bucket is the NAS copy; the B2 copy is the
  storage owner's custody mirror of it. Add no backup target on `garage-k3s`.
- **Retired local store.** `weather-pg-local` (bucket `<retired-local-backup-bucket>` on
  `garage-k3s`) took the archive until 2026-11-28. It stays declared with its
  data, has no `retentionPolicy` (nothing prunes it) and the instances can no
  longer reach it. Deleting that bucket is a separate, approved step; delete
  nothing in it before then. A restore from it now needs its own path: a drill
  Cluster whose isolation NetworkPolicy admits `garage-k3s` :3900 (the scheduled
  restore drill admits only B2) and whose ObjectStore
  reads `s3://<retired-local-backup-bucket>/<archive-prefix>` with the old reader key, or a revert of the
  repoint followed by an on-demand Backup.
- **Offsite route of record.** The offsite copy of the database is the
  storage owner's `<custody-copy-job>` mirror of bucket `<nas-backup-bucket>`
  (prefix `<database-custody-prefix>`; until 2026-11-28 the mirror of
  bucket `<retired-local-backup-bucket>`), verified per object on B2. `WeatherOffsiteStale` reads
  the oldest of the last verified base custody, the last verified WAL custody
  and the newest base at the source,
  with a 36 h threshold. The newest base on B2 is normally about 43 h old (base
  at 09:15 UTC, copied by the next day's 06:15 UTC run); WAL keeps PITR current.
  That age is verification age, not restore proof: offsite RPO and RTO are
  measured by the weekly restore drill from B2 (see "Restore drill"). Longhorn B2
  backups of the Garage volumes are no longer the
  database's offsite route.
- Alerts (rules kept outside this repository): `WeatherDbBaseBackupStale` (>26 h) and
  `WeatherDbWalArchiveStale` (>30 min). Inspect with
  `kubectl -n weather get backups.postgresql.cnpg.io,scheduledbackups,objectstores`
  (use the qualified `backups` name; other CRDs share it) and
  `pg_stat_archiver`. Never delete WAL by hand, disable archiving, or mint a
  replacement key. The storage owner delivers the archive writer key straight into the
  namespace, and Weather's own Secret bundle has no copy: ask the storage owner to deliver
  the existing key again.
- WAL floor: 288 × 16 MiB ≈ 4.5 GiB/day at idle. Re-measure
  `pg_stat_wal.wal_bytes` after Tempest ingest starts, and expand storage
  through source if needed.

### WAL archive (weather#334)

The WAL archiver and the daily base backup write to ObjectStore `weather-pg-archive`
(bucket `<nas-backup-bucket>` on the NAS-backed Garage in the cluster, retention 7 days), so
archiving continues during a WAN outage. While the NAS-backed Garage is unreachable, WAL
archiving fails and `pg_wal` grows until it is back; watch the volume.
The restore drill reads the B2 custody copy of `<nas-backup-bucket>`, not the archive itself
(see "Restore drill"). The retired store `weather-pg-local` (to 2026-11-28) stays declared
for its history.
The writer and reader Secrets (`weather-pg-archive-s3-{writer,reader}`) are provided by the
storage owner and carry only `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`; the Garage
region `garage` comes from the sidecar env in `object-store-archive.yaml`, not from the
Secret. The dated key-name attestation is
`deploy/k8s/database/weather-pg-backup-credential-contract.yaml`; refresh it with its
metadata-only probe after any credential change.
Read archiving state with
`kubectl -n weather get objectstores.barmancloud.cnpg.io weather-pg-archive -o jsonpath='{.status}'`.

### Backup freshness

`WeatherDbBaseBackupStale` fires when the newest available Barman base backup is over 26 h old
(the daily base runs at 09:15 UTC on a standby), or when the metric is absent.
1. `kubectl -n weather get scheduledbackups weather-pg-daily` (LAST BACKUP) and
   `kubectl -n weather get objectstores.barmancloud.cnpg.io weather-pg-archive -o jsonpath='{.status}'`
   (`lastSuccessfulBackupTime`, `firstRecoverabilityPoint`).
2. `kubectl -n weather get backups.postgresql.cnpg.io` shows a failed Backup and its message. The
   usual causes are NAS-backed Garage reachability or a writer authentication failure.
   A standby that is not ready also skips the run.
3. Re-run once with a one-off `Backup` (`method: plugin`, plugin `barman-cloud.cloudnative-pg.io`)
   after fixing the cause. Never mint a replacement key; ask the storage owner,
   who delivers it, to deliver the existing key again. If bases fail for more than 7 days, have the storage owner check the retained
   base/WAL chain and applicable retention before any pruning. The current archive's
   declared retention is the ObjectStore's `retentionPolicy: 7d`.

### WAL archive freshness

`WeatherDbWalArchiveStale` fires when `pg_stat_archiver` reports no archived WAL for 30 min
(`archive_timeout=300s` forces a segment at least every 5 minutes), or when the metric is absent.
1. `kubectl -n weather get cluster weather-pg -o jsonpath='{.status.conditions}'`: check
   `ContinuousArchiving`.
2. In the primary: `select * from pg_stat_archiver;` (`failed_count`, `last_failed_wal`) and the
   plugin sidecar's logs.
3. Fix the cause (NAS-backed Garage reachability or the writer key). Never delete WAL by hand or disable archiving;
   `pg_wal` grows until archiving resumes, so watch the volume.

## Switchover

Do not expect the `kubectl cnpg` plugin on the operator's workstation. Pick a healthy streaming
standby, then:

```sh
kubectl --context vallery -n weather patch clusters.postgresql.cnpg.io weather-pg \
  --type merge --subresource status -p '{"status":{"targetPrimary":"<standby>"}}'
```

Measured on 2026-10-24 (`weather-pg-1` → `weather-pg-2`, writer inserting every
0.5 s): **14.7 s** without a successful write. Every prior row was present on
the new primary, and quorum sync re-formed with the old primary as a replica.

## Data checksums

Every instance runs with PostgreSQL data page checksums (weather#354), so a page
that changed on disk or in memory fails its read instead of being replicated,
backed up and restored as data. `bootstrap.initdb.dataChecksums: true` in
`deploy/k8s/database/cluster.yaml` keeps them on a re-bootstrap; it changes
nothing on a running cluster. Check with `show data_checksums` (`on`) on each
instance; a mismatch shows as `checksum_failures` in `pg_stat_database` and as
`invalid page` errors in the log.

Checksums can only be turned on offline, and on every member of a replication
set together (a later `pg_rewind` between a member with and one without
checksums corrupts pages). The procedure that turned them on, for a re-run or a
copy of this database without them:

1. Check that no base backup and no restore drill is running. Check the cluster is healthy with three ready
   instances and archiving, and take an on-demand `Backup` (`method: plugin`,
   plugin `barman-cloud.cloudnative-pg.io`); wait for `completed`. Prove it
   restorable with `scripts/restore-drill.sh run <id>` once the off-site copy
   holds it (see "Restore drill"; the read keys stay in namespace `weather`).
2. Hibernate: `kubectl -n weather annotate clusters.postgresql.cnpg.io weather-pg --overwrite cnpg.io/hibernation=on`.
   The operator deletes the primary pod, then the replicas, keeping every PVC;
   each instance shuts down cleanly. Wait for the `cnpg.io/hibernation`
   condition with reason `Hibernated` and no `cnpg.io/cluster=weather-pg` pods.
   Then take a Longhorn snapshot of each data volume and keep it for 7 days.
3. For each data PVC (`kubectl -n weather get pvc -l cnpg.io/cluster=weather-pg,cnpg.io/pvcRole=PG_DATA`),
   delete any earlier Job of the same name (the name is fixed per PVC, so an old
   one blocks a re-run), then render and apply the Job in
   `deploy/maintenance/pg-checksums-job.yaml`:

   ```sh
   img=$(kubectl -n weather get clusters.postgresql.cnpg.io weather-pg -o jsonpath='{.spec.imageName}')
   kubectl -n weather delete job pg-checksums-<pvc> --ignore-not-found --wait
   sed -e "s|__INSTANCE__|<pvc>|g" -e "s|__IMAGE__|$img|g" deploy/maintenance/pg-checksums-job.yaml | kubectl apply -f -
   ```

   Convert one volume first and read its log (`after: ... checksum_version=[1]`),
   then run the other two side by side. Each Job refuses unless
   `pg_controldata` shows a clean shutdown and skips a volume that already has
   checksums. When all have completed, delete the Jobs so that no pod holds a
   volume.
4. Wake: `kubectl -n weather annotate clusters.postgresql.cnpg.io weather-pg cnpg.io/hibernation-`.
   Wait for `Cluster in healthy state` with three ready instances, then check
   `show data_checksums` on each instance, streaming synchronous replication,
   archiving and `https://weather.vallery.net/api/healthz`, and take an
   on-demand `Backup`.

If a Job refuses (an unclean shutdown), wake the cluster so that it recovers,
then hibernate again. `pg_checksums` writes the control file last, so an
interrupted run leaves the instance without checksums but intact; run its Job
again before waking. The outage is the whole hibernation: about ten minutes at
3 GiB per instance, most of it the primary's smart shutdown (up to 180 s) and
volume attach and detach.

## Restore drill

The CronJob `weather-pg-restore-drill` (weather#33, `deploy/k8s/restore-drill/`) restores
weather-pg from the off-site copy every Tuesday at 11:40 UTC. One run
(`restore_drill.py`, in the `weather-app` image, as ServiceAccount
`weather-pg-restore-drill` with a namespaced Role):

0. The init container `policy-ready` holds the pod until its own egress policy is
   in force. It probes the public HTTPS listener `one.one.one.one:443`, outside
   Kubernetes ingress policies; the runner's egress denies HTTPS. Resolution must
   produce a global IPv4 address. The API is unsuitable here because the runner
   permits its translated port. CoreDNS metrics are unsuitable because their
   ingress policy can reject a connection independently of the runner's policy.
   The gate requires two consecutive ICMP port-unreachable replies, 0.25 s apart,
   identified through Linux `IP_RECVERR` and `MSG_ERRQUEUE` (ICMP origin, type 3,
   code 3). For this public target the reported offender must be the pod's default
   gateway, discovered from its routing table: a remote firewall's rejection does
   not count. For the media drill's API target, service reverse NAT rewrites that
   offender to the API Service address. These are the observed kube-router
   rejection paths. `ECONNREFUSED` alone is
   insufficient: a down TCP listener sends a reset with the same errno. Open
   connections, resets, DNS failures, timeouts without that ICMP evidence, and
   other errors never establish readiness. The entire gate has a 30 s deadline,
   including resolution, and fails closed. It logs `egress policy in force` only
   after both replies; the drill container cannot start before it succeeds.
1. Refuses to start while the drill Cluster `weather-pg-restore-drill-copy` exists (one
   fixed name: the Role grants `get` and `delete` on it only).
2. Renders `copy.yaml` and creates that one-instance Cluster. It recovers to the end of the
   WAL the B2 custody copy holds through ObjectStore `weather-pg-restore-drill-reader`
   (`drill.yaml`, also at `deploy/acceptance/restore/drill.yaml`, kept by Argo CD:
   `s3://<custody-bucket>/<database-custody-prefix><archive-prefix>`, read-only key
   `<custody-reader-secret>`, referenced in place), with no WAL archiver, on a volume
   whose reclaim policy is Delete, owned by the Job. RBAC cannot limit `create` by name, so
   the estate's admission policy `weather-restore-drill-boundary` admits a Cluster from the
   drill's ServiceAccount only with that name, no `plugins`, no `backup` and that reader
   store as its only source. The NetworkPolicy `weather-pg-restore-drill-instance` admits
   only DNS, TLS to public addresses (B2) and the API endpoint port.
3. Measures **RTO** (Cluster created to healthy) and **achieved RPO** (drill start minus
   the last replayed transaction in the recovery log).
4. Reads, as `weather_api`, the station view and the `obs_st` and `rapid_wind` rows
   inserted in the day before the restored point (less 10 minutes) on the copy and on a
   production standby. Also compares all `weather.editorial_revision` and
   `weather.weather_event_revision` rows by `recorded_at`, and films (`weather.video`)
   by `created_at`, through that same cutoff. These counts include private and withdrawn
   history; they do not use visibility-filtered public views. Revision timestamps are
   immutable, and ordinary film replacement/withdrawal preserves its creation time and
   row. History reads use read-only transactions and require the comparison source to
   be a standby. Every count must match. The installed pgvector version must equal
   the restored image's `pg_available_extensions.default_version` (both must exist), the copy out of
   recovery, and RPO and RTO within 24 h each (`recovery.drill_rpo_target_hours`,
   `recovery.drill_rto_target_hours`; the CronJob passes them in seconds).
5. Deletes the copy and waits until its claims are gone. A failed run keeps the copy for
   inspection until the Job's TTL (one day) deletes the Job and, with it, the copy.

The log ends with one line `weather_pg_restore_drill_receipt {...}`: `source_tier`,
`rto_seconds`, `rpo_seconds`, their limits `max_rto_seconds` and `max_rpo_seconds`,
`rto_within_target`, `rpo_within_target`, `rows`, `history_cutoff`, `step` and `result`. A failed
operation includes its exception type in `error`; the last `step` names the failing
phase without exposing database content. The Job fails on any mismatch, and the
generic `KubeCronJobSuccessStale` alert fires when no run has succeeded for two intervals.
Run one now with `scripts/restore-drill.sh run <id>` (a Job created from the CronJob;
print the manifest with `scripts/restore-drill.sh plan`).

When changing the gate, first prove that each target opens from a Job whose
egress permits it, using bounded retries for startup filtering, then that it
produces the expected ICMP rejection under the drill's own policy. Use temporary
Jobs with a TTL, never bare Pods. A failed listener or an unrelated ingress
rejection is not proof. Inspect `kubectl -n weather logs job/<job> -c policy-ready`
as well as the drill receipt. A failed gate fails the Job; existing Job-failure
and stale-CronJob-success monitoring covers it. After a successful drill, remove
its completed Job and verify that the copy and its claims are gone.

The operator wrapper requires GNU `timeout`. Before creating a Job it refuses
any active database or media drill Job, or an existing database drill copy.
It polls every 10 seconds, limits each API invocation to 30 seconds, and bounds
the whole command to three hours. A missing Job, unavailable API or missing
receipt exits nonzero with the failing step. A timeout leaves the Job intact:
inspect its state before retrying. For a different operator-side budget, set
`RESTORE_DRILL_TIMEOUT_SECONDS`, `RESTORE_DRILL_POLL_SECONDS` and
`RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS` to positive integer seconds; these do
not change the Job's own deadline.

These are historical measurements, not the latest drill status. Read the CronJob's
`lastSuccessfulTime` and the receipt for the run being evaluated:

```sh
kubectl -n weather get cronjob weather-pg-restore-drill -o custom-columns=NAME:.metadata.name,LAST_SUCCESS:.status.lastSuccessfulTime
```

| Run | Source tier | RTO | RPO | Rows |
|---|---|---|---|---|
| 2026-11-20, storage owner's custody drill 2 (manual) | B2 | 1135 s to healthy, 548 WAL segments replayed | last restored transaction 5 min 46 s before healthy | equal to the standby |
| 2026-11-28, `weather-pg-restore-drill-proof-1` (first scheduled-template run, a Job from the CronJob) | B2 | 122 s to healthy | 8965 s (last restored transaction 07:36:41 UTC, the end of the base backup copied to B2; the custody copy's WAL then ran daily) | equal: station 1, `obs_st` 1439, `rapid_wind` 28754 in the day before the restored point |

Before weather#33 the drill was a sentinel PITR drill run from a workstation. Measured
on 2026-10-24 (`pitr20261024a`, the then-current B2 store): **RTO 74 s** (restore start to
verified readback), **RPO 1 s** against the target (60 s sentinel resolution); a NAS-archive
run of it proved `weather-pg-archive` under weather#334. Production RPO for an unplanned loss
is bounded by `archive_timeout` (300 s) plus the archive lag; from the off-site copy alone,
by the custody copy's lag as well.

After a real production recovery, give the recovered cluster a new Barman
`serverName`. Never point a recovered writer at the source archive prefix.
For a lost database, media bucket, or both, follow the ordered
[real-loss recovery sequence](recovery.md#real-loss-recovery-sequence), including
its current client-binding prerequisite, write-loss accounting and untested
cut-over boundary. A successful drill alone does not make its copy production-ready.

## pgvector update

An image upgrade supplies new extension files but does not upgrade an existing
database's SQL objects. The restore drill reports `vector` (installed),
`vector_default` (available) and `vector_matches`; it fails on missing or unequal
versions without altering the restored database. See PostgreSQL's
[ALTER EXTENSION documentation](https://www.postgresql.org/docs/16/sql-alterextension.html)
and the [pgvector upgrade instructions](https://github.com/pgvector/pgvector#upgrading).

1. Check the current primary, healthy replicas and WAL archiving. Take a uniquely
   named on-demand Backup using the configured plugin, wait for `completed`, and
   record its name, backup ID and start/stop times in the task. Confirm its base
   backup and the required WAL are available in the recovery source. A successful
   backup status alone is not a restore test. Do not overlap a database rollout,
   migration, another restore drill or a worker-loss exercise.
2. Rehearse on a disposable restored copy using the same PostgreSQL image. With
   no existing drill copy, `scripts/restore-drill.sh plan` renders the existing
   isolated, one-instance copy template for a manual rehearsal. Check namespace
    quota, worker fit and storage capacity before creating it. Record the copy's
    UID, backup ID and recovered point, and prove its recovery state and the same
    row-count comparisons as the regular drill. The read-only restore credentials
    stay in the namespace. Never restore over production. **Establish cleanup
    before creation:** the plan has `ownerReferences: []`; its expiry label does
    not delete it. A manual rehearsal needs a reviewed owner Job with bounded
    lifetime and TTL, as the scheduled drill uses, or the
    [checked manual cleanup](recovery.md#manual-copy-cleanup) below. Do not change
    ownership after a refused deletion to get around the refusal. A retained
    copy blocks every later drill using this fixed name.
3. On that copy, compare installed and available versions, verify the update path
   exists in `pg_extension_update_paths('vector')`, and run the transaction below
   first with `ROLLBACK` replacing `COMMIT`. Confirm the original version returns.
   Then repeat with `COMMIT` and check vector operators, a temporary vector-table
   insert, and the application's search SQL. No production rows need to be written
   for this rehearsal. Keep the original backup and WAL as the post-commit recovery
   point; pgvector has no supported downgrade script. Delete only the rehearsal
   copy after recording the result and confirming the source backup is retained.
4. Immediately before production, refresh the backup if necessary, reconfirm
   archiving and the primary, and record the pre-update UTC time. Run on that
   primary in database `weather` as the extension owner or a local superuser,
   using `psql -X -v ON_ERROR_STOP=1`. The guard below makes a missing or mismatched
   version an error, so the connection exits without committing it:

   ```sql
   BEGIN;
   SET LOCAL lock_timeout = '5s';
   SET LOCAL statement_timeout = '60s';
   ALTER EXTENSION vector UPDATE;
   DO $$
   DECLARE
     installed text;
     available text;
   BEGIN
     SELECT extversion INTO installed FROM pg_extension WHERE extname = 'vector';
     SELECT default_version INTO available FROM pg_available_extensions WHERE name = 'vector';
     IF installed IS NULL OR available IS NULL OR installed IS DISTINCT FROM available THEN
       RAISE EXCEPTION 'vector version does not match the image';
     END IF;
   END $$;
   SELECT extversion FROM pg_extension WHERE extname = 'vector';
   COMMIT;
   ```

   Record the successful commit's UTC time. No cluster hibernation or image roll
   is required; lock acquisition and the update are bounded by the timeouts above.
   On an error, leave the transaction aborted and investigate before retrying.
5. Verify installed equals available on the primary and replicas, synchronous
   replication and archiving, `/api/healthz`, and a public search with results
   (see [search checks](search.md#checks), with a current data window). Confirm
   embedding writes remain healthy. Take a post-update backup, wait until the
   off-site source includes the committed update, then run the regular on-demand
   restore drill. Its receipt must show matching updated versions and row counts,
   and successful cleanup. Remove the completed drill Job after recording its
   receipt. Keep the task open until these checks pass.

Before commit, `ROLLBACK` is the recovery path. After commit, reverting the drill
code or image does not undo the extension update: restore a **new** cluster from
the recorded pre-update backup to a point before the transaction, verify it and
cut clients over using the recovery runbook. Preserve the original cluster and
all data, and account for writes after that restore point before any cutover.

## Schema, migrations and durable work

Weather owns the `weather` schema and the `public_api` views inside its
dedicated `weather` database. Revision `0001_baseline` (#74) holds the
slice-1 schema, `0002_api` (#14) adds the API's views, `0003_publication`
(#18) the publication catalog, `0004_search` (#25) the search tables, `0005_events` (#41)
weather events, `0006_render` (#15) the frozen solar schedule and render segments, `0009_stills`
(#38) hour slots, archived originals and comparison stills, `0007_previews` (#39) delayed
previews, `0010_cleanup` (#19) the staging inventory and the deletion and object-lifecycle
audits, `0011_gc_kept` (#19) its `gc_kept` marker, and `0008_keograms` (#37, chained after
`0011_gc_kept`) keogram status and bins; all are
inline DDL and import no application module. The restore-drill schema `weather_recovery_drill` is not Alembic's;
the baseline and `alembic check` leave it alone.

| Relation | Purpose |
|---|---|
| `station`, `device` | Retained identities; serials stay in `device.private_id` |
| `telemetry_receipt` | Raw bytes plus SHA-256 for every admitted packet; `(received_at, id)` btree for reproject |
| `obs_st`, `rapid_wind`, `evt_precip`, `evt_strike`, `device_status`, `hub_status`, `obs_air`, `obs_sky` | Typed family rows; unique `(device_id, message_type, source_ts, row_idx)` |
| `weather_day` | One row per America/Denver day, keyed by `local_date` (23, 24 or 25 hours) |
| `job`, `outbox` | Durable work and causal events |
| `public_api.observations` | Public union view of all families (security barrier) |
| `weather_event`, `weather_event_revision`, `weather_event_day` | Events (0005): identity, immutable trigger-stamped revisions with the non-empty interval and provenance CHECKs, per-revision day links ([events runbook](events.md)) |
| `public_api.event_revisions`, `public_api.event_revision_markers`, `public_api.event_days` | Security-barrier event views for the feed (0005) |
| `public_api.obs_st`, `public_api.rapid_wind`, `public_api.station` | API views (0002): typed, gated double-precision columns plus `received_at`, `inserted_at`, `valid` and the allowlisted `invalid_fields`; the station alias. No row filter, so no security barrier; that keeps them flattenable onto the `source_ts` btrees |
| `upload_intent`, `media_asset`, `publication`, `publication_asset`, `video`, `withdrawal`, `product_tombstone` | Publication catalog (0003, #18); see [media operations](media.md) |
| `public_api.assets`, `public_api.videos` | Public media views (0003; security barrier, embargo and `ends_at + 630 s` guards) |
| `embedding_profile`, `search_document`, `search_embedding` | Search (0004): profiles, immutable public-text revisions (final withdrawal, generated English `tsvector`) and unit-norm `vector(2560)` rows bound to the document's text hash. See [search operations](search.md) |
| `public_api.search_documents`, `public_api.search_vectors`, `public_api.search_lexical()` | Security-barrier search views (0004): current public documents past their embargo, and their vectors; a SECURITY DEFINER full-text function with the same filter, so the partial GIN index serves `@@` |
| `hour_slot`, `archival_still`, `still_derivative`, `public_api.stills` | Hourly stills (0009, #38): UTC hour slots keyed by `starts_at` with the `weather_day` FK (a trigger keeps each inside its day); one selection revision per (camera, slot) with the same-day composite FK, its segment, its camera's still publication and the original's (id, class, sha256), one active per (camera, slot); sanitized derivatives keyed by (still, role). See [media operations](media.md#hourly-originals-and-comparison-stills) |
| `keogram`, `keogram_bin` | Keograms (0008, #37): per-segment status (`pending`/`published`/`partial`/`unavailable`/`failed`, CHECKed result and `public_not_before >= capture_upper_bound + 630 s`) and the streamed bins (one selected capture and ≤512-pixel column per bin; private, deleted once the PNG commits). See [pipeline operations](pipeline.md#keograms) |
| `public_api.keograms` | Security-barrier keogram view (0008): nothing before `ends_at + 630 s`, no asset or metadata before the publication's embargo; `public_api.videos` is replaced with the same columns so `keogram_state` reports `failed`/`unavailable` |
| `solar_cycle`, `segment` | Frozen civil-twilight schedule keyed on `(site, cycle_date)` and one render segment per camera and kind (0006, #15); current segments of a camera never overlap (`btree_gist` exclusion). See [pipeline operations](pipeline.md) |
| `staging_chunk`, `staging_deletion`, `object_event` | Staging inventory (one row per sealed chunk, kept after deletion), the two-phase staging deletion audit, and the append-only object lifecycle audit (`unavailable`, `expired`, `gc_deleted`, `purged`); `media_asset.state` gains `expired` and `state_changed_at` (0010, #19). See [media operations](media.md#staging-cleanup-and-pressure) |
| `analysis`, `analysis_revision`, `ai_raw_response` | AI descriptions (0012, #23): one head per video (state machine, CAS base), append-only revisions pinned to media SHA-256, model, prompt/schema and evidence hashes, and private raw replies capped at 24 h by CHECK. The API reads only `public_api.video_analyses`. See [intelligence](intelligence.md) |
| `editorial_operator`, `editorial_subject`, `editorial_revision`, `editorial_audit` | The private editor (0013, #44): the one-user allowlist (seeded `jason` via `weather-editor`), one CAS head per edited video or event, immutable full-state revisions (human description bound to web SHA-256 and evidence hash, public/private tags, favorite, note, event revision) and immutable audit rows. See [editor](editor.md) |
| `weather.video_editorial_state`, `public_api.video_editorial` | The one effective-description rule (0013): a human description is active only while its binding matches the current rendition and evidence. The public view (security barrier) exposes the active description, the editorial revision and public tags only |

`obs_st` and `rapid_wind` also carry `inserted_at` (0002; `clock_timestamp()` on insert, `-infinity` for older rows), which export cursors snapshot on. They carry a btree on `source_ts`, so current conditions
(#14) read the newest row by index. The other families use BRIN.

### Slice-2/3 DDL removed from the baseline

The baseline does not create the catalog, media, publication, keogram, still,
preview, event, editorial, search or hour-slot tables (#41 has since added events in `0005_events`). Their earlier DDL is at
commit `fc34b83` in `app/weather/db/schema_v1.py` and `app/weather/db/ddl_v1.py`.
That includes the privacy CHECKs (original/bucket/visibility equivalence,
content addressing, the 630-second preview margin, withdrawal reasons) and the
`security_barrier` views over assets, segments, videos, keograms, stills,
previews and events. Each owning issue (#18, #19, #37, #38, #39, #41, #44, #25,
#23) re-creates its tables in its own expand-only migration, with those CHECKs
and its public view behind a security barrier. #18 has done so for
`media_asset`, `video` and the publication tables (`0003_publication`). `0004_search` (#25) replaced the
v1 `search_document`/`embedding_profile` design. #15 did so for
`solar_cycle` and `segment` (`0006_render`), and #38 for the hour slots and stills (`0009_stills`). #39 did so for `camera_preview` and
`public_api.previews` (`0007_previews`), and #37 for the keogram tables and view (`0008_keograms`).

## Connection and role custody

Application processes read `username`, `password` and `ca.crt` from
`/var/run/weather-db` (override the directory with
`DATABASE_CREDENTIAL_DIRECTORY`). Basic-auth Secrets are `weather-pg-<role>`;
the CA comes from CNPG's `weather-pg-ca`. The engine verifies both the CA and
hostname for `weather-pg-rw:5432`, database `weather`. CNPG renews the CA every
90 days, seven days before it ends, and the mounted file follows. The engine reads
`ca.crt` again for each new connection, so no service needs a restart. Never log
an engine URL, Secret, environment dump or raw database exception.

`DATABASE_HOST` selects a different CNPG Service in the same namespace. Unset means
`weather-pg-rw`; an explicit value must be a lowercase DNS label, start with a letter,
end in `-rw` (primary) or `-ro` (standby), and fit in 63 characters. Empty values,
URLs, ports, paths, IP addresses, wildcards and qualified domains fail engine creation
with `DatabaseConfigurationError`, without logging the value or falling back. The
database, port, role validation and verify-full TLS are unchanged. Change the host,
mounted CA and network selectors together, following [recovery](recovery.md#4-prepare-the-new-databases-production-binding-not-rehearsed).
The database drill's source reader uses the same setting and validation, defaulting
to `weather-pg-ro`; its isolated copy target is separate. The CI-only URL is not a
recovery setting. A bad binding prevents startup/readiness and is visible through
the existing workload and endpoint health alerts.

`weather.db.connection.wait_for_database` retries the first connection for up
to 60 seconds with backoff, because kube-router programs a new pod's
NetworkPolicy a few seconds after start. The migrator, the scheduler and the
reproject command call it. The receiver's drain doesn't need it: it retries
every second while the spool holds receipts.

| Role | Capability |
|---|---|
| `weather_migrator` | Database/schema owner, DDL and migrations |
| `weather_ingest` | Insert on station and device, select on their non-private columns (not `private_configuration`); select/insert on receipts and family rows; no update/delete |
| `weather_worker` | Read/write `job` and `outbox`; select/insert `weather_day`; select/insert `media_asset`, `upload_intent`, `video` with UPDATE only on the columns the publisher writes; select/insert the append-only `publication`, `publication_asset`, `withdrawal`, `product_tombstone`; the fence sequence; select/insert search documents and vectors, update only a document's `visibility`, `withdrawn_at` and `index_status`; select only `id, device_id, source_ts, values, quality` of `evt_precip`, `evt_strike`, `obs_st` and a device's `station_id` (event rules); select/insert events, revisions and day links, update an event's `revision` pointer; select/insert `solar_cycle` and `segment`, updating only the render result columns; select/insert `keogram` (update only its status columns) and `keogram_bin` (update its sample, delete); select/insert `hour_slot`, `archival_still` and `still_derivative`, updating only a selection's `active`/`retired_at` and a derivative's `state` (both one-way); select on `public_api.obs_st` and `public_api.rapid_wind` for the sidecar weather block (#15); no receipts, serials or other telemetry |
| `weather_api` | Select the `public_api` views (including the two search views `stills` and `keograms`) and execute the two value-gating functions and `search_lexical`; no base-table access or `weather` schema usage |
| `weather_editor` | The operator listener only (#44): select the allowlist; select/insert editorial heads, revisions and audit (head `revision`/`updated_at` update only); #41's event hooks (select/insert events, revisions, day links, `weather_day`, insert `hour_slot`, update an event's `revision`); select/insert `outbox` and `job`; #25's replace/withdraw on `search_document`; select `video`, `publication_asset`, `analysis`, `analysis_revision`, `video_editorial_state`; select the receipt columns the receipts export serves (not `receiver_incarnation`). No DDL, telemetry or catalog writes, no `public_api` access. `weather_api` has nothing in the `weather` schema; `weather_worker` reads `video_editorial_state` for the AI/search projection |

Neither ingest nor API can delete telemetry. No telemetry retention trigger,
TTL or cleanup job exists. Station replacement adds a new device validity
epoch at the same site; it does not erase prior receipts or observations.
Default privileges revoke `EXECUTE` from `PUBLIC` on every function the
migrator creates, so a later function is private until granted.

## Expand/contract migrations

The head is `0025_object_put`; the chain runs `0001_baseline` … `0013_editorial` … `0025_object_put` (check `app/migrations/versions/` for the newest head). `0001_baseline` has run on production, so every change is
expand/contract. Add a new revision with inline DDL; never edit an applied
revision or import current application modules into one. `models.metadata`
describes the current schema for `alembic check` and must change in the same
commit as the revision.

The app image contains `alembic.ini`, `app/migrations` and the schema package.
`python -m weather.db.migrate` waits up to 60 seconds for the first connection
and up to 120 seconds for all five CNPG-managed roles, then execs
`python -m alembic upgrade head`. `env.py` runs every revision in one
transaction with `lock_timeout` 10 s and `statement_timeout` 60 s, so a
migration fails rather than queueing behind live traffic. A long backfill
belongs in its own job, not a revision. Startup failure is generic and does
not disclose credentials.

`weather-migrate` is a tokenless Argo **Sync** hook at wave 1, after the
Cluster at wave -5, with a 300-second deadline, no automatic retries and a
one-day completed-job TTL. Every DB-client workload runs at wave ≥2. Don't use
PreSync for a database the same Application creates.

For each schema change:

1. Add compatible columns/tables/views with a new revision and update
   `models.metadata`.
2. CI (the `application` check) upgrades an empty database to head, re-runs the upgrade and
   requires `alembic check` to be clean.
3. Build and promote the app digest through `build.yml`; the migrate hook runs
   that digest.
4. Observe the migration Job complete and `alembic current` at the expected
   head, then Argo Synced/Healthy at the promoted digest.
5. Remove obsolete columns/views only in a later compatible revision, after
   every running image has stopped depending on them.

Production downgrade is explicitly disabled. Restore a compatible image with
an expanded schema, or use #6's PITR procedure when a data recovery is required.
Never drop the namespace, database, Cluster, PVCs, buckets or retained tables
to redeploy. Keep source revisions, image digests and recovery coordinates.

## Calendar and the public view

`weather.db.days.ensure_days(connection, start, end)` inserts the missing days
of an inclusive range (at most 366), with their UTC `hour_slot` rows, local offset and
fold (#38). Bounds come from the pinned Python time
model (`weather.timemodel.weather_day`), so PostgreSQL's timezone data never
decides a day. Existing rows never change, and the worker cannot update or
delete them. The scheduler keeps today and the next seven days present.

`public_api.observations` has this stable contract for ingest/API work:

| Column | Meaning |
|---|---|
| `id` | Opaque observation UUID |
| `station_alias`, `device_alias` | Public aliases; never serials or hardware IDs |
| `message_type` | `obs_st`, `rapid_wind`, `evt_precip`, `evt_strike`, `obs_air`, `obs_sky` |
| `observed_at`, `received_at` | Original source instant and retained receipt arrival |
| `row_idx` | Zero-based row in the source packet |
| `values` | Only allowlisted metric keys; a value is numeric only when its row and field are valid, otherwise null |
| `quality` | `valid` flag, a fixed public reason vocabulary and the allowlisted invalid fields |

`device_status` and `hub_status` are deliberately absent from the public
union. The numeric key allowlist is `PUBLIC_METRIC_KEYS` in the baseline
revision. Extend the view through a new revision when a new public metric is
qualified; unknown keys and arbitrary quality text never pass through. The
view is a security barrier, so an API-role predicate function can't see the
private columns it hides. Direct API-role access to base tables stays denied.

## Job ownership and atomic completion

Enqueue work and an outbox cause using a caller-owned transaction. Idempotency
keys bind the kind/topic, payload and original deadline. Reusing a key for
different work raises a conflict. Retrying can move `not_before`, but never
changes `deadline`; database triggers reject deadline changes, and a lease can
never outlive the deadline. New work after an expired deadline needs a new,
explicit identity.

`claim(kinds=…)` takes only the scheduler's registered kinds, using
`FOR UPDATE SKIP LOCKED`. A job of an unregistered kind stays queued until a
release registers it, or until its deadline expires it. Each claim increments
`attempt`, which is the fencing token. Heartbeat and completion require the
same attempt and an unexpired lease. The scheduler runs one handler at a time,
renews its 60-second lease every 15 seconds and stops stale attempts.

Register source-owned handlers in `weather.scheduler.handlers.register`:

```python
async def aggregate(context):
    # Prepare external immutable inputs before the bounded write transaction.
    async def write(connection):
        # Use this connection for catalog changes and causal outbox inserts.
        ...
    await context.commit(write, result={"updated": True})

def register(registry):
    registry.register("aggregate", aggregate, topics=("metric.changed",))
```

`JobContext.commit` locks the owned row, runs catalog writes and completes the
job in one transaction. If completion finds the lease stale or expired, the
catalog writes roll back too. Do not open an independent transaction inside a
handler for publication writes. External uploads must be immutable;
uncommitted orphan objects are reconciled by their owning pipeline issue.
If a network failure makes the final commit acknowledgment uncertain, read the
original job/catalog identities after reconnecting; both changes share one
transaction.

Outbox dispatch locks pending rows with SKIP LOCKED and creates idempotent jobs
before marking those rows dispatched in the same transaction. A row whose
topic has no route is left pending for 10 minutes, so a newer scheduler can
route it during a rollout, and is then **quarantined**: `dispatched_at` is set,
`job_id` stays null and `error='unregistered_topic'`. Later rows still
dispatch. Deploy the scheduler that routes a new topic before its producer;
the scheduler uses the Recreate strategy, so two versions never overlap. After the
route ships, re-queue the retained rows as `weather_worker`:

```sql
UPDATE weather.outbox SET dispatched_at=NULL, error=NULL WHERE error='unregistered_topic';
```

Never delete an outbox row merely to make a queue or alert green.

The scheduler's periodic tick runs every 60 seconds in one transaction. It
enqueues `days:<local date>`, which fills `weather_day` for today and the next
seven days, and its idempotency key and deadline are fixed per day, so repeated
ticks are no-ops. The tick then prunes up to 1,000 rows each of routed outbox
rows dispatched more than 30 days ago and finished jobs whose deadline passed
more than 30 days ago. Quarantined outbox rows are kept.

The scheduler Deployment (one replica, wave 2, `Recreate`) is included in the root
kustomization and runs the pinned application image.
Its only egress is CNPG plus DNS; its metrics listener accepts `observability`
on port 9000. It has no Kubernetes token or RBAC.

## Query planning: JIT is off

`jit: 'off'` is set in `deploy/k8s/database/cluster.yaml`. The public views are security barriers with per-row subplans, so the planner's cost estimates run into the millions. Above `jit_above_cost`, every read compiled JIT code. On 2026-10-27 that was 1.47 s of a 1.55 s `public_api.stills` query; with JIT off the query took 63 ms. CNPG applies the change by reload, with no restart. To check a slow public read, run `EXPLAIN (ANALYZE)` read-only on the primary and look for a `JIT:` block.

## Failure signals

| Metric | Interpretation/action |
|---|---|
| `weather_scheduler_database_ready` | Zero: inspect database health/role/CA prerequisites; do not print credentials |
| `weather_scheduler_tick_failures_total` | Periodic work or retention failed; check DB health and the sanitized log class |
| `weather_jobs_failed_total{reason="handler"}` | Failed handler attempts, including retries and attempts whose failure update does not commit; inspect the sanitized exception class and retained job |
| `weather_jobs_terminal_failures_total{kind,reason="handler"}` | Owned running jobs whose final handler failure committed as `failed`; inspect the retained job and its handler |
| `weather_jobs_terminal_failures_total{kind,reason="attempts_exhausted"}` | Jobs whose last attempt never reported back: its lease ran out and the job was marked `failed`. Check restarts, memory kills and handler duration of the process that ran it |
| `weather_job_leases_lost_total` | Check node/DB latency and handler transaction duration; never force a stale completion |
| `weather_outbox_dispatch_failures_total` | Dispatch transaction failed; check DB availability. Events remain durable |
| `weather_outbox_quarantined_total` | A producer emitted a topic with no route; ship the route, then re-queue the rows |

## Disposable integration path

`Dockerfile.ci` derives from the production PostgreSQL 16.16 / pgvector
mirror (`scripts/ci_integration.sh` reads the expected PostgreSQL version from the
`weather-pg` imageName tag and fails when the CI image differs), adds a named UID/GID 1001 and checksum-pinned Python/uv tooling.
Its pinned Node stage and separate `ci/browser/` lock install Playwright 1.64.1
and all three browser families at image build time. Browser dependencies use
the dated Debian main, updates and security snapshots. Their package notices
remain in `/opt/weather-browser-tools`, and browser distribution notices remain
in `/opt/ms-playwright`. Runtime checks use that readable shared browser path;
they never run apt or install browsers in an unprivileged validation container.
The recipe copies `/opt/ffmpeg` from the qualified digest-pinned application
image, retaining its licenses. Its final UID 1001 build step verifies FFmpeg
9.0.2 and libx264 on Debian 13, PostgreSQL 16.16, and all browser executable
paths. Browser launch and fixture qualification remain in the CI browser tests.
Before apt changes, the recipe retains the production base's tzdata package
version and Denver TZif checksum. Both the final image build and integration
runner verify that exact file remains unchanged. Integration reports base and
current package versions alongside pinned Python tzdata/IANA versions; it never
changes global timezone configuration or `TZPATH`.
It is the CI validation image, not an application runtime or another database
service. Build it through `build.yml` (row `weather-ci` in `ci/images.tsv`), pin
its returned digest as the `weather-ci` runner set's `job_image` in the
maintainer's CI runner configuration, and run the normal bootstrap plus `scripts/ci.sh all` in that image.

`ci.sh integration` delegates `scripts/ci_integration.sh`. The script refuses
non-Linux, root or out-of-cluster execution; it creates an isolated temporary
socket-only PostgreSQL, creates test roles/extension, upgrades an empty
database (holding only a stand-in drill sentinel schema, which must survive)
and the test database to head, re-runs the upgrade, checks both Alembic diffs,
and runs real constraints/privacy/concurrency tests. Several pytest processes share
those tests, each with a server of its own that starts from a copy of the upgraded
test database. The script checks exact PG/extension versions
and the integration marker before destructive **test-only** truncation. A trap
stops each disposable server and removes only its unique temporary directory.
Never run PostgreSQL, these integration tests or image builds on a workstation.
