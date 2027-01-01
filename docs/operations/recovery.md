# Database and media recovery

This page is the ordered procedure for a lost database, a lost media bucket, or
both. [database.md](database.md) defines the backup contract and the isolated
database drill. The media drill and its measured times (#77) follow below.

In the commands below, replace `<context>` with the kubeconfig context for the
cluster running Weather. Each command names its namespace explicitly.

## Real loss: recovery sequence

Restore into new objects, prove their contents, then move clients. Keep the
original database, volumes, buckets and archives. A recovered drill copy is
never a production destination: its storage is disposable and its backup and
availability settings are deliberately incomplete.

**Readiness limit (2026-12-27): the production cut-over is not rehearsed.**
`DATABASE_HOST` now selects a separately named CloudNativePG (CNPG) Service, defaulting to
`weather-pg-rw`. An isolated restored-copy application read proved the paired
host/CA binding and rejection of the wrong hostname and CA. This removes the
hard-coded-host prerequisite; it does not prove writer fencing, production
cut-over, replacement archiving or reconciliation of later writes. Steps 4 and 6
still require those incident-specific checks. Do not substitute the CI-only
database URL. See [Rehearsal status](#rehearsal-status) for the scope of the proof.

### 1. Stop the writers, then preserve the recovery point

**Stop first.** Each minute of damage costs more than a record made a minute later, and the stop
needs neither Git nor the database. A failed replica with healthy peers calls for normal
database repair, not for this page.

1. Hold Argo CD, then stop everything that writes. Self-heal starts a scaled workload again
   within minutes, so the annotation comes first. The cleanup flags are set while the pipelines
   are at zero, so that one that starts by mistake deletes nothing:

   ```sh
   kubectl --context <context> -n argocd annotate applications.argoproj.io weather \
     argocd.argoproj.io/skip-reconcile=true --overwrite
   kubectl --context <context> -n weather scale --replicas=0 deployment/pipeline-skycam-east \
     deployment/pipeline-skycam-west deployment/pipeline-frontyard-1 deployment/scheduler \
     deployment/media-maintenance deployment/intel deployment/api deployment/tempest-receiver
   kubectl --context <context> -n weather set env deployment/pipeline-skycam-east \
     deployment/pipeline-skycam-west deployment/pipeline-frontyard-1 \
     WEATHER_CLEANUP_ENABLED=false WEATHER_CLEANUP_STALE_ENABLED=false
   for job in weather-pg-restore-drill weather-media-restore-drill; do
     kubectl --context <context> -n weather patch cronjob "$job" -p '{"spec":{"suspend":true}}'
   done
   kubectl --context <context> -n weather get jobs,pods -o wide
   ```

   These are `tempest-receiver`, `scheduler`, `pipeline-skycam-east`, `pipeline-skycam-west`,
   `pipeline-frontyard-1`, `intel`, `media-maintenance` and the editor, which writes through
   `api`; the public site shows no data meanwhile. `media-maintenance` is easy to miss: every two
   minutes it resolves pending uploads against the catalog and both buckets, with the writer
   keys. `weather-preview` only reads the database. While `tempest-receiver` is stopped,
   broadcasts are lost for good, so do not leave it stopped longer than the damage needs.
2. Suspend a maintenance or migration Job that still runs
   (`kubectl --context <context> -n weather patch job <job> -p '{"spec":{"suspend":true}}'`).
3. Prove the stop on processes, not on desired replicas. No pod of a writer is left, also none in
   `Terminating`. A pod on a node that does not answer has **not** stopped: have the node's owner
   confirm that the node is off. Look again after five minutes, because a sync that was already
   running can start a workload once more: then repeat step 1. When the database answers, no
   session of a writer may be left:
   `SELECT usename,application_name,state FROM pg_stat_activity WHERE usename LIKE 'weather\_%';`

**When a part of this is not there:**

| Missing | What to do |
|---|---|
| Git, its mirror or CI | Nothing above needs them. The annotation stays until step 5 is merged and applied. |
| The database, or its quorum | The same stop. Without a standby that answers, a new cleanup decision fails before its file is touched, but do not rely on it: another instance can become primary at any time. Skip the session check, and make it when the database is back, before anything starts. |
| The Kubernetes API | Running pods go on, and nothing here can stop them. Ask the storage owner to make the staging share read-only and to refuse the writer keys at the object store, and the node's owner to stop the nodes of the writers. This is not rehearsed. Repeat step 1 as soon as the API answers. |

4. Now make the record in the private incident task: the last known-good UTC time, the first bad
   transaction or missing object, source revision, running image digests, source archive
   identity, available base/WAL range, the last acknowledged receipt and the stopped-writer time.
   Do not publish logs or row data. For corruption, select a time **before** the damage for the
   point-in-time recovery (PITR). For total loss, select the latest point proven recoverable from a
   complete base plus continuous write-ahead log (WAL). A successful backup Job is not proof that
   its offsite copy is complete. Check the actual source through the storage owner's restore
   procedure, referenced in the maintainer's private recovery notes. If the base or required WAL
   is missing, stop and state the last proven point; do not guess a later target.
5. Make the stop durable in Git, in this order:
   1. In this repository, one pull request with one line: `- ../recovery` under `components:` in
      `deploy/k8s/kustomization.yaml`. The prepared component
      [`deploy/recovery`](../../deploy/recovery/kustomization.yaml) holds every writer above at zero,
      `WEATHER_CLEANUP_ENABLED` and `WEATHER_CLEANUP_STALE_ENABLED` at `'false'` in all three
      pipelines, and both drills suspended. Leave the workloads' own files as they are: the
      required checks expect their normal values there.
   2. Disable automated sync of the Weather Application through its owning configuration, and
      record the exact former setting.
   3. Check both on the cluster and in `main`. Only then remove the annotation
      (`argocd.argoproj.io/skip-reconcile-`). Removed earlier, it lets Argo CD start every writer
      with cleanup on.

   From here apply only named recovery objects. Do not sync a root or use prune. The migration
   hook is also a writer; do not let a full application sync run it against the old database or
   an unverified copy.
6. Stop collectors if staging cannot safely hold the outage
   ([runway](media.md#capacity-projection)). Preserve the receiver spool and staging claims; never
   clear them to restart. Keep public traffic off the recovery target until its privacy state is
   checked.

`Prune=false,Delete=false` protects the annotated objects from Argo pruning and
application deletion. It does **not** suspend sync, stop writes, stop CNPG's own
reconciliation, prevent manual deletion, or turn an `initdb` declaration into a
restore. Keep the old Cluster and its protected claims declared and retained;
give the replacement its own name and protection. Never delete `weather-pg` to
free its name, and never patch its generated Services to select the new cluster.

### 2. Restore the database/catalog first

For **bucket-only loss**, retain the healthy database: take a consistent catalog
inventory while publication and cleanup are fenced. Do not roll telemetry back
just because media is missing. For **database loss**, restore the catalog before
deciding which media objects are needed. For **loss of both**, restore database,
then media, then validate the pair, and only then enable application writes.

For an isolated rehearsal use [Restore drill](database.md#restore-drill) or the
manual-copy path in [pgvector update, step 2](database.md#pgvector-update). Check
quota, schedulable capacity and storage room first; use one drill at a time.
The manual plan has no owner Job. Establish the supported, exact-copy cleanup
path described there **before** creating it; an expiry label is not a janitor.

For a real replacement, prepare a reviewed recovery Cluster manifest using the
current production PostgreSQL image and sizing, with these explicit differences:

- A unique recovery name, production storage and `Prune=false,Delete=false` on
  the Cluster and inherited claims. No drill owner reference, expiry label or
  disposable StorageClass. Do not promote the fixed-name drill copy in place.
- Replace `bootstrap.initdb` with `bootstrap.recovery`, using a verified read-only
  source. Set `recoveryTarget.targetTime` to the chosen UTC point when recovering
  from corruption; pin a verified `backupID` if required. For total loss, recovery
  to the available WAL end measures the achieved point rather than promising it.
  For the production replacement, include the database/owner settings and role
  management described in step 4 before creating it. The unmodified drill keeps
  the backed-up role state instead.
- The source `externalClusters[].plugin.parameters.serverName` remains the
  **original** Barman server name. Keep the source ObjectStore read-only and
  unchanged. Initially omit the writer plugin and backup schedule entirely.
- Restore first with one isolated instance, no application ingress and no public
  route. Retain the logging restrictions. Check NetworkPolicy selectors against
  the new cluster name; source selectors do not automatically follow a rename.

Wait for recovery to finish. On the new primary, use a local `psql -X -v
ON_ERROR_STOP=1 -d weather` session for read-only checks:

```sql
SELECT pg_is_in_recovery(); -- must be false
SHOW data_checksums;        -- must be on
SELECT extversion FROM pg_extension WHERE extname = 'vector';
SELECT default_version FROM pg_available_extensions WHERE name = 'vector';
SELECT version_num FROM public.alembic_version;
SELECT count(*) FROM public_api.station;
SELECT count(*), max(inserted_at) FROM public_api.obs_st;
SELECT count(*), max(inserted_at) FROM public_api.rapid_wind;
SELECT bucket, state, count(*) FROM weather.media_asset GROUP BY bucket, state;
```

Require the installed extension to match the image, the schema to be compatible
with the selected application image, and the intended damage to be absent. Record
the recovered transaction time from recovery output; a newest observation alone
does not prove the last restored editorial transaction. Compare the same bounded
telemetry window as the drill with the retained source when readable. Also check
catalog/publication relationships, withdrawals, editorial revisions and jobs
affected by the incident; equal telemetry counts alone do not prove these.

### 3. Account for everything after the restore point

The interval from the restored point to the stopped-writer time is a **loss
interval**, not automatically replayed good work. List telemetry, publications,
editorial changes, withdrawals and queued work in it. Keep the old database and
any verified exports as evidence. WAL after a bad transaction is not a selective
undo log: replaying it also replays the damage.

Unacknowledged receiver receipts still in the spool can drain through normal
deduplication. Receipts acknowledged before the loss may no longer be in the
spool. Reprojection needs retained receipts; neither the Tempest hub nor the
cameras can recreate arbitrary lost history. Re-render only from verified
surviving staging/originals. Reapply verified later withdrawals and privacy edits
before serving an older catalog, or leave the affected publications unavailable.
Do not blindly requeue restored jobs or reset publication fences.

Preserve objects newer than the restored catalog. They can be the only copy of
post-point work. Leave expiry, orphan deletion and bucket lifecycle deletion stopped
until their disposition is known, and staging cleanup until
[step 7](#7-turn-cleanup-on-again). Record irrecoverable gaps in
the incident task; discarding unique surviving data requires the maintainer's
decision, not a successful restore test.

**Seven days is the PITR contract, not indefinite undo.** If damage is discovered
after the last good base and its required WAL have expired, the current archive
cannot undo it. The offsite mirror is not an independent promise of a longer
PITR window. Ask the storage owner to check retained historical versions and
retired archives without deleting or changing them; their existence is not proof
of a usable recovery chain. Without a verified older copy, overwritten/deleted
telemetry, catalog and editorial history cannot be reconstructed by this
procedure. Media retention and source-frame expiry can separately make a product
impossible to recreate even when its catalog row survives.

### 4. Prepare the new database's production binding (not rehearsed)

Use an application image containing the supported `DATABASE_HOST` setting.
Prepare one reviewed configuration change while clients remain stopped:

| Binding | Required change |
|---|---|
| Host | Set `DATABASE_HOST=<recovery-name>-rw` on every application client, including the migration process. The value is a short, lowercase Service name in the same namespace, at most 63 characters, starting with a letter and ending in `-rw` or `-ro`. Empty values, URLs, ports, paths, IPs, wildcards and qualified domains fail configuration without fallback. Never redirect the old CNPG-owned Service. |
| Trust | Project `<recovery-name>-ca` into each client's `ca.crt`, keeping hostname verification. The old `weather-pg-ca` does not establish trust in a new CNPG CA. |
| Roles | Retain the role names and existing `weather-pg-{migrator,ingest,worker,api,editor}` references; their names need not match the new Cluster. Restore role/password alignment through CNPG's declared management and test logins without reading values. Set `bootstrap.recovery.database: weather`, `owner: weather_migrator` and `secret.name: weather-pg-migrator` in the replacement manifest before creating it; the owner is not one of the four managed application roles. The unmodified drill instead preserves historical role state. |
| Network | Admit the new `cnpg.io/cluster` selector in client egress and replacement ingress/replication policies; cover the API/editor, preview, receiver, scheduler, pipelines, intel, media maintenance and migrator. Do not widen to the whole namespace. |
| Operational readers | Update the role-login acceptance Job, backup schedule and NAS/offsite drill source and comparison target. Do not leave future drills testing the abandoned history. |

In an isolated test, require a real application read through the new Service and
CA and rejection of an incorrect hostname/CA. A local superuser SQL read or the
existing drill's `ssl=require` connection does not prove production `verify-full`.
Inventory all references rather than changing only the API. Keep the old binding
recorded so it can be restored before any replacement writes.

#### Binding inventory

The application clients below all call `weather.db.connection.create_database_engine`.
Set `DATABASE_HOST` in the application container's `env` and replace the CA source
in its projected database volume. Both settings are necessary; a new host with the
old CA fails verification. Keep `DATABASE_CREDENTIAL_DIRECTORY` and the projected
file names unchanged. CA renewal is still read on every new connection.

| Client | Manifest / CA projection |
|---|---|
| `weather-migrate`: migrator, including the Alembic process | `deploy/k8s/migrate/migrate.yaml`, `database` volume |
| `tempest-receiver`: receiver and receipt drain | `deploy/k8s/receiver/receiver.yaml`, `database` volume |
| `scheduler` and its queued jobs | `deploy/k8s/scheduler/scheduler.yaml`, `database` volume |
| The three pipelines: `pipeline-skycam-east`, `pipeline-skycam-west`, `pipeline-frontyard-1` | Each Deployment in `deploy/k8s/pipeline/deployments.yaml`, `database` volume |
| `intel` | `deploy/k8s/intel/intel.yaml`, `database` volume |
| `media-maintenance`: scheduled upload-intent recovery and inventories | `deploy/k8s/media-maintenance/deployment.yaml`, `database` volume |
| `api`: API and editor listener | `deploy/k8s/application.yaml`, **both** `database` and `database-editor` volumes; both engines use the same `DATABASE_HOST` |
| `weather-preview`: preview readers | `deploy/k8s/preview/preview.yaml`, `database` volume |
| `scripts/import_verdify_history.sh` | No host of its own: it loads into the database that the `api` pod uses. Run it only after the cut-over is proven |
| One-off CLI / maintenance clients | Publication, reconciliation, reprojection, pipeline and scheduler commands use the same engine; render each Job with the same host/CA pair before running it |

NetworkPolicies are additive. Inventory **all** matching policies, not only the
shared one. The exact database selector appears in
`deploy/k8s/database/network-policies.yaml` (shared client egress and instance
ingress/replication), `migrate/migrate.yaml`, `receiver/receiver.yaml`,
`scheduler/scheduler.yaml`, `media-maintenance/network-policy.yaml` and
`pipeline/network-policy.yaml` under `deploy/k8s`.
Create separately named policies for the replacement's ingress and replication;
retain the original Cluster's policy. Update every matching client egress rule to
the intended target, without admitting the whole namespace. Also check placement
selectors in the new Cluster manifest against its new name.

Operational readers have separate bindings:

- `deploy/acceptance/restore/role-logins.yaml`: set `PGHOST` to the replacement
  primary and project its CA at `/auth/ca.crt`. Keep `PGSSLMODE=verify-full`.
- `weather-pg-restore-drill` (`deploy/k8s/restore-drill/cronjob.yaml`): the production comparison reader uses
  `DATABASE_HOST`, defaulting to `weather-pg-ro`. Set it to the replacement's
  `-ro` Service and project the replacement CA into `database`. The copy target
  remains separate. The default path remains compatible with an older application
  image; an explicit override requires the new image and fails closed otherwise.
- The database drill's `copy.yaml`, `drill.yaml` and `restore_drill.py` under
  `deploy/k8s/restore-drill/` identify the archive source, original Barman server
  name and receipt source path. Point future drills at the replacement's **new**
  archive only after it has a proven base/WAL chain and offsite copy. Keep old
  history available as a separate recovery source. Update the production backup
  schedule's Cluster reference too.
- `deploy/acceptance/restore/media-drill/catalog-init.sh` separately names the
  catalog archive path and Barman server for backup listing, base restore and WAL
  restore. Update all three together. The media drill's API and driver connect to
  their **pod-local** catalog: `media-drill.yaml` supplies the loopback host alias
  and `media-drill/keys.sh` issues its throwaway certificate. Keep that isolated
  pairing; do not point a media drill at the production replacement.

Before applying the binding, render the full configuration and inspect all of
these clients, hooks and future Job templates. A running process keeps its host
and pools until restarted; changing a template alone does not move an existing
Job. Prove each intended role can log in before resuming its writes. This inventory
does not authorize a production switch during a drill.

Before enabling writes, give the replacement three healthy instances with the
production synchronous-replication and placement settings. Enable its Barman
writer with a **new, unique `serverName` and an empty destination prefix**. The
source name in `externalClusters` is still the old name; the writer name in
`spec.plugins` is new. Never point a recovered writer at the source archive
prefix, even if the old primary is down. Coordinate the new WAL prefix with the
storage owner's offsite-copy configuration, retain the old history, and update
restore readers. Require fresh archiving, a completed base backup, its verified
offsite copy, and a restored-copy check before calling recovery protection ready.

### 5. Restore media and repair its hash metadata

Have the storage owner restore the lost bucket into a **new destination**, using
the private bucket/custody procedure. Do not copy over the damaged bucket or run
delete/sync-delete. Keep originals private. A full media drill is meaningful only
after a complete custody copy of `weather-media`, not during its copy pass.

Use the catalog selected in step 2 as the inventory: bucket, object key, SHA-256,
byte length, content type and availability/withdrawal state. Inventory both
`weather-media` and `weather-originals` even if only one was lost. Preserve extra
objects separately; do not invent catalog rows from a bucket listing.

For every object restored into the new destination:

1. Download the selected source object/version and hash **all bytes**. Compare
   length and SHA-256 against the catalog and the content-addressed key. Do not
   use an S3 ETag as SHA-256. On mismatch, quarantine the candidate and leave its
   catalog entry unavailable in the recovery copy; never bless it with metadata.
2. Upload verified bytes under the same key, with the catalog content type and
   user metadata `sha256=<verified lowercase digest>` (S3 header
   `x-amz-meta-sha256`). This is what `ObjectStore.put` and the media drill driver
   do. Create only absent keys; on an existing key require a matching full read.
3. HEAD must return the expected length and `x-amz-meta-sha256`, and a GET must
   hash to the same value. Prove an identical-content publish is idempotent on
   the isolated destination before resuming its real writers.

**A byte-for-byte custody copy alone is insufficient.** Offsite restores can lack
the user hash metadata. Ordinary media serving and `reconcile-objects` can still
accept a same-sized object; that reconciler checks existence and size, not the
hash metadata. But `publish.publisher.upload` raises `ObjectConflict` on an
existing object without the expected hash, and `verify` raises `ReadbackFailed`.
Pending-publication reconciliation can therefore orphan an intent. Do not resume
publishers just because a restored image returns 200.

If a bulk restore already populated the **new, isolated destination** without
metadata, use the storage owner's metadata-replacement operation only after
verifying the current bytes and retaining the source copy. Preserve content type
and all other required metadata, replace `sha256`, then repeat HEAD and full GET.
This operation is **not rehearsed here**; the safer proven drill pattern is to
write verified bytes with metadata into an empty destination. Never delete an
object in production to make the publisher upload it again.

Run `weather reconcile-objects --bucket weather-media` and then
`weather reconcile-objects --bucket weather-originals` **only against the recovery
pair**, after metadata verification. A missing bucket, authorization failure or
bulk missing-object circuit breaker is a stop, not proof of individual loss.
Increase `--max-missing-ratio` only after verifying the exact genuinely lost set;
it changes catalog availability. Retain that set and confirm no other rows changed.
These CLI invocations were **not run in the current walkthrough**: it created no
restored media destination. The scheduled media drill does run both, on one day's
objects that it wrote with metadata into its own empty store; it passed on
2026-12-30, with its startup-isolation gate repaired. That proves neither a full
bucket restore nor the metadata replacement described above.

### 6. Cut over and prove the result (not rehearsed; do not run in a drill)

Keep all writers stopped while applying the paired host/CA/network change and
the restored media endpoint binding (`GARAGE_ENDPOINT` for the object stores).
Logical bucket names stay `weather-media`
and `weather-originals`; a differently named storage bucket needs a tested
mapping, not an assumed environment override. Verify the configured endpoint
does not still point to the damaged store.

Before starting readers, require the restored schema to support the selected
application image. If it needs an expand migration, run only the intended
migration hook against the replacement first and verify the resulting revision;
all other writers remain stopped. Then bring up internal readers. Check the station/history APIs, a restored day,
a full and range media GET, search and editorial state. A withdrawn or unavailable
asset must fail closed, originals must return 404, and the request-time
600-second privacy guard must still hold. Do not expose the older catalog until
post-point privacy changes have been reconciled.

**Before the first pipeline starts, cleanup is off.** An older catalog does not know what
happened after its restore point, and both rules then delete the only copy of frames:

- `WEATHER_CLEANUP_ENABLED`: a segment whose release point was recorded after the restore point
  counts as never started. Once it has a final state, its render directory goes about 13 hours
  after its end, although its raw input is gone already. A film that the catalog calls published
  also releases its blocks and chunks when the bucket has lost it, and with them every other
  directory of that segment, whatever its recipe. And each ordinary deletion that was pending at
  the restore point is carried out.
- `WEATHER_CLEANUP_STALE_ENABLED`: a render directory whose segment the catalog does not have at
  all is removed 37 hours after its last write.

Start workloads by taking their entry out of `replicas:` in `deploy/recovery/kustomization.yaml`,
one release at a time. Leave the patch with the cleanup flags as it is until step 7:
without it, the pipelines' own files turn cleanup on. The required checks refuse a recovery in which
the patch does not set both flags.

Check three places for all three cameras: the patch is in `main`, both flags are `false` in the live
Deployment while it is at zero, and after the start
`weather_staging_cleanup_enabled{camera}` and `weather_staging_stale_cleanup_enabled{camera}` are
0. If one is not, scale that pipeline back to zero. Start one camera and check it before the next.

Resume `tempest-receiver`, `scheduler`, one pipeline per camera
(`pipeline-skycam-east`, `pipeline-skycam-west`, `pipeline-frontyard-1`) and
`intel` deliberately, one replica each; verify fresh telemetry, receipt drain, new
publication and archiving. Then allow editor writes through `api`. Resume
`media-maintenance` last, because it marks uploads that it cannot resolve as
orphaned: first check its database and media endpoint bindings, then that
`weather_media_maintenance_last_success_timestamp_seconds{stage="cycle"}` advances
over two cycles (two minutes each). A Ready pod does not prove a pass.
`weather-preview` came back with the readers. Restore collectors and schedules to their recorded
settings. Cleanup stays off until [step 7](#7-turn-cleanup-on-again).
Re-enable automated sync through its owning Git configuration only when Weather's
desired state matches the recovered system, the patch that keeps cleanup off included. Verify the intended revision,
Synced/Healthy, running bindings and public `/api/healthz`, not just green CI.

**Rollback boundary:** before replacement writes, stop readers and restore the
recorded old binding only if the old database/media pair is known good. After the
replacement has accepted writes, neither reverting Git nor flipping a Service
merges two histories. Fence writers, preserve both pairs, reconcile the divergence
and recover forward. Keep the damaged objects and source archives; their eventual
deletion is a separate data-retention decision.

**When the resume was interrupted,** by another fault or a change of operator, do not go on from
memory. Read the live state first: the annotation of step 1, the sync mode, the replicas, each
client's database host, and both cleanup flags in `main`, in the Deployments and in the metrics. The
incident task says for which camera step 7 was finished, and when each flag was turned on. A
pipeline that runs with a flag on **without that record** goes back to zero at once. Then read all
that it deleted since it started:

```sql
SELECT name,class,reason,bytes,decided_at,unlinked_at FROM weather.staging_deletion
WHERE camera_id='<camera>'
  AND (decided_at >= '<start>' OR unlinked_at >= '<start>' OR unlinked_at IS NULL)
ORDER BY decided_at;
```

A row without `unlinked_at` can be a file that is gone already: the pass removes the file first and
writes the time afterwards. Look whether each of these files is still there, and compare with the
saved list of step 7 when there is one.

Continue at the first step whose check does not hold.

### 7. Turn cleanup on again

Cleanup off means that staging only grows, and at 90% the collectors stop writing pictures. Work
out the [runway](media.md#capacity-projection) when the pipelines start. If it is too short, ask
the storage owner for more room, or copy finished directories elsewhere. Never turn cleanup on to
make room.

What ends the stop is a settled inventory: for **each** camera all of these hold, and the incident
task has the evidence.

1. Step 3 is finished: each item in the loss interval is recovered, or recorded as lost.
2. Both buckets passed step 5, with every byte of the restored objects hashed, and
   `weather reconcile-objects` then found nothing missing in either. `available` in the catalog
   alone is no proof.
3. Every directory under `/staging/render/<camera>/` has its segment. Compare the names
   (`<cycle_date>_<kind>_r<revision>-<recipe>`) with:

   ```sql
   SELECT cycle_date,kind,revision,current,state,mezzanine_recipe,mezzanine_through,
     finalized_at,ends_at FROM weather.segment WHERE camera_id='<camera>' ORDER BY starts_at;
   ```

   A directory with blocks is **not** settled when its row is missing, when its `<recipe>` is not
   exactly the row's `mezzanine_recipe`, when `mezzanine_through` is empty, or when the row is
   finalized but the film's three renditions did not pass item 2. The recipe matters: once a
   segment is published, cleanup removes **all** its directories, also one of another recipe that
   may hold newer frames. Let the pipeline finish a segment whose recipe matches. Copy every other
   directory off the share and compare the SHA-256 of every file. When in doubt, keep the original.
4. Every deletion that was pending at the restore point is known. This must return no row whose
   file you still need. The next pass carries out the ordinary ones (`p3`, `stale_tmp`,
   `finalized`, `late_render`) without asking again whether the file may go; only a chunk's
   content is compared first. The stale ones wait for their own flag and qualify anew:

   ```sql
   SELECT id,class,name,reason,bytes,decided_at FROM weather.staging_deletion
   WHERE camera_id='<camera>' AND unlinked_at IS NULL ORDER BY decided_at;
   ```

   Never clear a row or remove its file by hand. While one is in doubt, both flags stay off.
5. There is a list of names, not only a count. `weather staging cleanup --camera <camera> --dry-run`
   prints only totals and leaves pending deletions out, so equal numbers can hide other files. Save
   in the incident task's private store:
   - every file on the share, from that camera's pipeline pod:
     `find /staging/sealed/<camera> /staging/tmp/<camera> /staging/render/<camera> -type f -printf '%p %s %T+\n'`;
   - the chunks that no film needs any more, which is the most that the chunk rule can delete:

     ```sql
     SELECT c.name,c.bytes,c.manifest_sha256 FROM weather.staging_chunk c
     WHERE c.camera_id='<camera>' AND c.state='present' AND NOT EXISTS (
       SELECT 1 FROM weather.segment s WHERE s.current AND s.camera_id=c.camera_id
         AND s.starts_at < c.window_end + interval '6 seconds' AND s.ends_at > c.window_start
         AND s.finalized_at IS NULL AND s.mezzanine_durable_at IS NULL
         AND coalesce(s.mezzanine_through < least(c.window_end,s.ends_at),true))
     ORDER BY c.window_start;
     ```

   Each chunk of this list belongs to a film that passed item 2, or whose matching directory of
   item 3 is there. Each file under `sealed/` and `tmp/` without a row in `staging_chunk` is known:
   the stale sweep can remove it. Copy away what is not explained.

Then turn it on in two releases, and write the time of each, per camera, in the incident task. In the
patch of `deploy/recovery/kustomization.yaml`, set `WEATHER_CLEANUP_ENABLED` to `'true'` first and leave
`WEATHER_CLEANUP_STALE_ENABLED` at `'false'`. Change the values; do not remove the entries. After the first pass, compare the names in
`weather.staging_deletion` since that time with the lists: one that is not on them means that the
release goes back at once. Set `WEATHER_CLEANUP_STALE_ENABLED` to `'true'` only when a day of passes
brought no surprise. What a pass has deleted does not come back with the revert.

When nothing is held any more, remove `- ../recovery` from `deploy/k8s/kustomization.yaml` and put
`deploy/recovery/kustomization.yaml` back as it was, for the next time.

### Manual-copy cleanup

The manual plan's expiry label does not remove its Cluster or claims. Keep one
operator on the fixed name and do not overlap a scheduled run. The copy's volume
has a single replica: losing the worker holding it can stall recovery until that
worker returns. Wait for the existing copy to resume, or abandon the run and
perform checked cleanup before retrying.

After recording the checks, read the live Cluster and require its UID to equal
the UID recorded
at creation, its `estate.vallery.net/disposable` label to be `true`, its operation
label to match this run, and both `spec.plugins` and `spec.backup` to be absent.
Verify the retained source is intact and that the copy accepted no application
writes. Check each copy claim's owner reference against that same Cluster UID;
record its PV/volume name and require the disposable StorageClass and Delete
reclaim policy. Stop on any mismatch.

Use a local manifest containing **only** that Cluster's API version, kind, name,
namespace and existing disposable label. File-backed deletion is the supported
drill path; a raw database DELETE may be refused by operator tooling. Do not add
the label to a production object or change ownership to obtain an exception.
Immediately before deletion, reconfirm the UID, disposable label and absence of
`plugins` and `backup` on the **live object**, not just on the deletion manifest,
before running:

```sh
kubectl --context <context> -n weather delete -f <checked-copy-only-manifest.yaml> --wait=true
```

This command deletes by name, **not by UID precondition**. If another operator or
run could have replaced the object between the check and deletion, stop and
resolve ownership instead. Wait for the exact recorded copy Cluster, pods, claims
and PV/volume to be absent. Do not remove finalizers or force-delete a volume.
Recheck production health and confirm the fixed drill name is free. Remove the
local manifest afterwards. Scheduled drills instead own their copy through a
Job and already implement UID-preconditioned cleanup inside the runner.

### Rehearsal status

This sequence separates read-only/source checks, isolated restore checks, and
production-only actions. Historical drill results below prove only their stated
scope. They do not prove a complete bucket restore or a production cut-over.

- The manual database-copy manifest renders with `scripts/restore-drill.sh plan`.
  The current template has no archiver and uses only the existing restore reader.
  It also has no owner Job, so a failed or completed manual copy is not cleaned
  up automatically. Its retained fixed name prevents the next scheduled drill.
- The scheduled drills' `policy-ready` probes use targets outside pod ingress
  isolation and require two ICMP port-unreachable replies rather than arbitrary
  connection failures. Re-prove both the allowed and denied paths after changing
  either target or its network policy; see the drill procedure below.
- The SQL and copy rehearsal results, with times, must be recorded for the run
  actually performed. No production cut-over, Argo mode change, writer fencing,
  archive write, complete bucket copy, metadata replacement or subsequent-write
  reconciliation is proven by rendering a manifest or reading the source code.
- The isolated host/CA connection test passed on 2026-12-27, as recorded below.
  No production command in steps 1–6 is claimed as rehearsed merely because its
  isolated equivalent or a historical drill passed.
- A synthetic, in-memory check on 2026-12-26 called the real publisher's `upload`
  and `verify` functions on matching bytes with missing hash metadata: they raised
  `ObjectConflict` and `ReadbackFailed`, respectively. With the expected metadata,
  the identical upload made no PUT and full verification passed. This proves the
  application behavior, not an offsite copy or a storage metadata-replacement call.

#### What the rehearsals taught

The full records are in the history of this file before 2027-01-02.

- **Application binding (2026-12-27).** The release image read a restored copy through the copy's
  own Service and CA. It refused a wrong hostname (TLS code 62) and the original Cluster's CA
  (code 19), and read again afterwards. Repeat both refusals: a superuser read or `ssl=require`
  proves nothing about the application. A network isolation check needs a target that a second Job
  *can* reach, else a refusal proves nothing either.
- **Manual database copy (2026-12-26).** A copy from B2 was ready 689 s after its bootstrap
  started, but 2,081 s after it was created, because the worker that held its single-replica
  volume failed. The copy went on by itself when the volume returned: wait for it before you
  start another.
- **Record the last replayed transaction before the bootstrap pod goes.** CNPG replaces that pod,
  and `pg_last_xact_replay_timestamp()` is empty after the promotion. The newest row is only an
  approximation of the recovery point.

## What can be restored, and from where

Names in angle brackets stand for values kept outside this repository; see [private names](../runbooks/README.md#private-names).

| Data | Production store | Offsite custody | Restore reader |
|---|---|---|---|
| `weather-media` objects (video, poster, keogram, still, sidecar) | Garage bucket `<media-bucket>` | B2 `<custody-bucket>`, prefix `<media-custody-prefix>` | Secret `<custody-reader-secret>` |
| `weather-originals` hourly originals | Garage bucket `<originals-bucket>` | B2 `<custody-bucket>`, prefix `<originals-custody-prefix>` | same |
| Catalog rows (`weather.media_asset`) | CNPG `weather-pg` | B2 `<custody-bucket>`, prefix `<database-custody-prefix>` (the custody copy of the Barman archive, base + WAL; the weather-pg drill's source) | Secret `<custody-reader-secret>` |

The custody reader is used where it already lives, in namespace `weather`. It is
never copied. A 403 response alone does not prove an object is absent. During the
positive copy pass it means "missing or not allowed", fails the drill, and names
the object in the receipt. For RPO estimation only, the drill treats a 403 as an
expected not-yet-copied object when it is newer than the newest readable candidate
in the same bucket. The positive control must succeed, each bucket must have a
readable candidate, and a 403 on an older candidate fails the drill. The procedure
does not assume that listing is unavailable.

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
databases, persistent volume claims (PVCs) or buckets. Its first init container, `policy-ready` (weather#351), holds
the pod until that policy is in force. It probes the API host and HTTPS port
injected by Kubernetes, which this drill's egress denies. Unlike the database
runner, the media drill cannot reach the API; unlike CoreDNS metrics, the API
has no destination pod ingress policy to confuse the result. Both gates require
two consecutive Linux error-queue ICMP port-unreachable replies and fail closed
after 30 s; a closed TCP listener alone cannot pass. See
[database.md](database.md#restore-drill), step 0, for diagnostics and the paired
allowed/denied connection checks. Read the `policy-ready` log as well as the
driver receipt, run one drill at a time, and delete the completed Job afterwards.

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

A drill's disk-backed `emptyDir` size limits total 37 GiB; these do not reserve
node ephemeral storage. Check actual free space before running it (see
[capacity envelope](deploy.md#capacity-envelope)). Historical runs below took
about 15 minutes; recovery and copy time depend on the selected data and source.

The recovery time objective (**RTO**, `rto_seconds`) runs from the driver's start (catalog copy ready) to the
first rendered day page; `rto_with_catalog_seconds` counts from the start of the
catalog restore. The recovery point objective (**RPO**) is the age, at the drill start, of the
oldest object that custody lacks **among the sampled candidates**: the first catalog row after the
newest candidate that custody holds. When custody lacks nothing, the RPO is the age of the restored
catalog's own recovery point, so a day on which nothing was recorded is not a late
copy. The two buckets are judged separately, because
custody copies them one after the other; the drill reports the larger RPO.

**Limits.** RPO and `rto_with_catalog_seconds` may each be at most 24 hours
(`recovery.drill_rpo_target_hours` and `recovery.drill_rto_target_hours` in
`ConfigMap/weather-database-policy`, passed to the drill in seconds), the same as for
the database drill. Above either, the drill fails. The receipt keeps two failures
apart: `rpo_ok: false` with `rpo_failures` means that custody could not be read well
enough to judge, `rpo_within_target: false` that the copy is too old (`null`: not
known). These limits are not the thresholds of the alerts on the age of the copies.

**What the RPO does not prove.** The candidates are a sample: the newest 40 rows of the restored
catalog, plus each bucket's newest of every hour for 21 days. An object that is missing in the
middle of an hour, outside those 40 and outside the restored day, is not looked for, and the drill
can pass without it. Custody is also read after the drill's start, so an object that arrives
meanwhile counts as present. The receipt says so in `rpo.measured`: `scope` is `sample`, with the
number of candidates and the start and end of the read. Only the restored day is compared object by
object. A complete inventory at one point in time is the storage owner's custody verification, not
this drill. A positive control (HEAD on a key just copied) must succeed.

## Recorded drills

These are historical results for the named revisions and data windows, not a
claim about the most recent run. Read the current schedule's success timestamp
and the receipt of the run being evaluated:

```sh
kubectl --context <context> -n weather get cronjob weather-media-restore-drill -o custom-columns=NAME:.metadata.name,LAST_SUCCESS:.status.lastSuccessfulTime
```

The full receipts of these two are in the history of this file before 2027-01-02.

| Run | Source | Objects of the day | RTO | RPO | Result |
|---|---|---|---|---|---|
| 2026-11-28, `weather-media-restore-drill-proof-1`, the first scheduled template | B2 | 588 of 588 (4.40 GB), no SHA-256 mismatch | 426 s, or 494 s with the catalog restore | 30,161 s (8.4 h) | Pass. Reconcile marked exactly the one deleted still; the day page and the restored still were served, the deleted still and an original answered 404 |
| 2026-11-17, operation `20261117k`, by hand | B2 | 587 of 588 (3.47 GB), one withheld on purpose | 590 s | 53,142 s (14.8 h), from the newest object in custody | Pass, with the same checks |

Both were before the limits above, which apply since 2026-12-30. In the second, the catalog came
from a base 17 days older than the media: check the age of the catalog's own recovery point, not
only that of the objects.

Ten attempts before the second one failed closed. Each found a fault of the drill, none a fault of
the restore.
