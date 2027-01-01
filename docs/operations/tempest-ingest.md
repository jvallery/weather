# Tempest receive and drain

`weather tempest-receiver` receives Tempest hub UDP broadcasts on port 50222, commits each datagram to a local SQLite spool, and drains the spool to `weather-pg`. It runs as Deployment `tempest-receiver` in `weather` (#5, `deploy/k8s/receiver/`). Integration, kill and outage tests run only in-cluster on the self-hosted runners, never on a workstation.

In the commands below, replace `<context>` with the kubeconfig context for the
cluster running Weather. Each command names its namespace explicitly.
Names in angle brackets stand for values kept outside this repository; see [private names](../runbooks/README.md#private-names).

## Deployment and data path

The Tempest hub is maintained outside this repository; Weather only listens. The hub broadcasts to 255.255.255.255:50222 on its own VLAN, `<receiver-vlan-id>`. The pod's second interface `net1` comes from the network attachment `weather/<receiver-network-attachment>`, which the network owner delivers (Argo Application `<network-attachment-application>`, `<private-network-repository>`): a VLAN child of `<receiver-trunk-interface>` holding one reserved address as a /32, with no gateway and no IPv4 routes. The receiver reads datagrams on `net1`, commits them to the spool PVC, and drains over `eth0` to `weather-pg-rw:5432` as `weather_ingest`. Home Assistant receives the same broadcasts independently.

- **Scheduling.** `replicas: 1`, `Recreate`, required affinity to the node label `weather.vallery.net/receiver-ready=true`. The node owner (`<private-node-repository>`) sets it only on workers that have the VLAN trunk and the `vlan`/`static` CNI plugins, at present `<receiver-node-a>` and `<receiver-node-b>`. The label does not say that the receiver is healthy. Before a label is withdrawn, move the receiver off that node. Only one pod can hold the address and the VLAN child, so never run a second receiver or a qualification pod alongside it.
- **Pod.** Restricted PSA: UID 10001, all capabilities dropped, read-only rootfs, seccomp `RuntimeDefault`, no hostNetwork, no service-account token. `SO_BINDTODEVICE` needs no capability.
- **Mounts.** `/etc/weather/telemetry`: ConfigMap `tempest-receiver` (`receiver.json`: `net1`, 768 MiB spool cap) plus Secret `weather-tempest` (bundle `<private-weather-bundle>`: `TEMPEST_HUB_SERIAL`, `TEMPEST_DEVICE_SERIALS`; no source IP). `/var/run/weather-db`: `weather-pg-ingest` and `weather-pg-ca`. `/var/lib/weather/telemetry`: PVC `tempest-receiver-spool` (1 GiB `<database-storage-class>`, `Prune=false,Delete=false`).
- **Network policy.** `tempest-receiver` allows egress only to `weather-pg` 5432 and kube-dns, and ingress only to `metrics` (9000) from `observability`. The `weather-app` Prometheus job scrapes it. There is no Service, IngressRoute or other listener for 50222.
- **Residual same-L2 risk.** NetworkPolicy governs `eth0` only. `net1` sits on the hub's VLAN, whose UDP senders are unauthenticated, so a well-formed spoofed datagram naming the configured serials would be admitted. The app never transmits on `net1`. The kernel does: link-up DAD/MLD/router solicitation, and ARP replies for the reserved address. The kernel also accepts that VLAN's router advertisements, so `net1` carries a SLAAC IPv6 address and an on-link /64 route (no IPv6 default route). Turning that off would need an `accept_ra`/`disable_ipv6` tuning step in the network attachment; restricted PSA cannot set it from the pod.
- **Rotating identities.** If a hub or station is replaced, update the configured serials through the maintainer's configuration process, let `weather-secrets` sync, then `kubectl --context <context> -n weather rollout restart deploy/tempest-receiver`. New devices are seeded at drain start.

Measured at commissioning (2026-10-25): `rapid_wind` every 3 s (~101 bytes per receipt), `hub_status` every 20 s (297 bytes), `obs_st` and `device_status` every 60 s (186 and 212 bytes). That is about 36,000 receipts and about 2 MB of raw bytes a day. The first canonical row landed 20 s after pod start.

### Health checks

```sh
kubectl --context <context> get nodes -l weather.vallery.net/receiver-ready=true   # the eligible workers
kubectl --context <context> -n argocd get application weather          # Synced Healthy
kubectl --context <context> -n weather get pods -l app.kubernetes.io/name=tempest-receiver -o wide
curl -fsS https://weather.vallery.net/api/v1/weather/current | jq '.data_state, [.metrics[].observed_at] | max'
```

`weather_telemetry_received_total`, `_spooled_total`, `_committed_total` and `_projected_total` advance together, every `weather_telemetry_rejected_total{reason}` stays flat, and `weather_telemetry_spool_depth` is 0. Without `ip` in the image, read `net1` from `/proc/net/route` (no `net1` rows), `/proc/net/if_inet6` and `/sys/class/net/net1/statistics/tx_packets`.

### Sustained receive failures

`/live` checks the receive thread and an in-memory failure history. It never
opens the spool or takes its mutex. Repeated `spool_write_uncertain` or
`internal_error` failures spanning at least 60 monotonic seconds make it
return 503. With the deployed 20-second probe period and default failure
threshold of three, Kubernetes initiates a container restart about 100–120
seconds after the first failure, plus the delay until the next failing
datagram. Shutdown can then take up to the 45-second termination grace.

A single failure followed by silence stays live indefinitely, as does a
receiver that has received nothing. Probes do not advance the failure history.
One successful append resets it immediately. An append refused because the
spool is full also resets it: restart cannot fix a blocked drain. Ordinary
admission rejections neither start nor reset the history. Unexpected
`internal_error` failures count because they too can leave the loop running
without storing anything; an isolated error still never triggers a restart.
The uncertainty counter measures failed attempts, not lost readings: an append
may raise after its transaction committed.

`/ready` also fails during a sustained receive failure, at critical spool
pressure, or when reading spool statistics raises. Unlike `/live`, readiness
and metrics may wait for the spool mutex; their failure cannot block the
independent liveness request.

### Storage recovery limits

A failed liveness probe restarts **the container, not the pod**. It is not a
repair for a filesystem that has become read-only or an underlying I/O fault.
Do not repeatedly restart the receiver as a substitute for storage recovery.

A disposable-volume pilot used one synthetic pending receipt and an explicitly
read-only container mount. The liveness probe killed the first container; the
second container in the same pod still failed spool startup with `EROFS`.
The file hashes were unchanged, with no quarantine directory. A replacement
pod mounting that same disposable volume writable reopened the pending receipt
and appended successfully. This tested a mount option, **not** a filesystem
remounted read-only by the kernel after an I/O error; it does not demonstrate
recovery from such an error by either container or pod replacement.

For a real read-only or failing volume:

1. Check the storage attachment and filesystem through the storage operator.
   Preserve the claim and all spool files, including `active/` and `quarantine/`.
   Have the storage operator preserve a recoverable copy before any repair.
2. Restore the underlying storage to a healthy writable state first. If the
   pod retains a stale mount after that repair, use
   `kubectl --context <context> -n weather rollout restart deployment/tempest-receiver` to replace
   the pod under its single-writer `Recreate` strategy. Never start a second
   spool writer, remove the claim, or force a read-write remount of a damaged
   filesystem.
3. Confirm `/live` returns 200, the receiver stays up longer than the failure
   interval with no further restarts, received/spooled/committed advance
   together, and spool depth returns to zero. If an unreadable generation was
   quarantined, depth zero alone does not prove recovery: preserve and recover
   its pending receipts through the storage operator.

`WeatherTempestPacketsStale` detects stopped observations.
`KubeContainerRestartLoop` detects at least three restarts in three hours
(five-minute hold); `KubePodCrashLooping` covers sustained CrashLoopBackOff
(15-minute hold). If a new image causes the failure, revert its image-pin
commit and let the deployment reconcile.

## Stale observations

Compare the public observation time with the latest station report. If the
station is current, follow [Health checks](#health-checks) and compare the
receiver's latest arrival with the last stored observation. Check the spool
and [drain errors](#drain-errors) before restarting anything. Confirm that
new observations reach the public page with advancing timestamps.

## Configuration

Project a public `receiver.json` and Secret `weather-tempest` into `/etc/weather/telemetry` (override with `TELEMETRY_CONFIG_DIRECTORY`).

- `receiver.json` requires `interface_name` (the NAD interface, `net1`). Optional: `hub_source_port`, `spool_directory` (default `/var/lib/weather/telemetry`), `capacity_bytes` (default 1 GiB), `future_seconds` (default 120), `metrics_port` (default 9000). Private fields and duplicate keys are rejected.
- Secret keys:
  - `TEMPEST_HUB_SERIAL`: the hub serial (required).
  - `TEMPEST_DEVICE_SERIALS`: a JSON array of 1–32 distinct ST serials (required).
  - `TEMPEST_HUB_SOURCE`: the hub IPv4 address (optional). When present, datagrams from any other source are rejected as `wrong_source`.

Values are bounded printable ASCII and are never trimmed, inferred or accepted from argv. Errors, metrics and object representations omit them.

## Admission

The socket is bound to the NAD interface with `SO_BINDTODEVICE` (Linux ≥5.7, no capability needed) and a wildcard address, so broadcasts are delivered; the `IP_PKTINFO` interface index is checked again per datagram. A datagram is spooled only if it is at most 4 KiB, arrived on that interface, and is a JSON object naming the configured hub or a configured ST serial. Everything else is counted under `weather_telemetry_rejected_total{reason}`: `oversized`, `wrong_interface`, `wrong_source`, `malformed`, `wrong_identity`, `internal_error`. None of them stops the receiver: it drops the datagram and reads the next one. `internal_error` is an unexpected failure while one datagram was handled, so any rise is a defect in the receiver and not bad input. A spool write that fails is counted apart, as `weather_telemetry_spool_write_uncertain_total`. An error of the socket itself ends the receive loop, and the pod restarts. A device packet without `hub_sn` is kept raw-only as `missing_hub_identity` and never projected. The receiver never transmits. Same-L2 spoofing of a well-formed packet remains a documented residual risk (P4).

## Tables

The ingest role (`weather_ingest`) has SELECT/INSERT only.

- `weather.telemetry_receipt`: one row per datagram: `raw_bytes`, `sha256` (checked by constraint), `received_at`, `parse_state` (`parsed`, `unsupported`, `quarantined`), `parse_reason`, `parser_revision`, `receiver_incarnation`. Raw bytes are authoritative and kept indefinitely.
- `weather.<family>` (`obs_st`, `rapid_wind`, `evt_strike`, `evt_precip`, `device_status`, `hub_status`, legacy `obs_air`, `obs_sky`): typed `values` plus a compact `quality` `{"valid", "reason", "invalid": [field names]}`. The key is `(device_id, message_type, source_ts, row_idx)` with `ON CONFLICT DO NOTHING`. Except for strikes, `row_idx` is the row's packet ordinal and the first receipt's row wins. Strikes use the next free ordinal within the device and source timestamp only when no existing row has equal canonical `values`. Numeric JSON spellings compare equally; receipt-dependent quality is not part of identity. Two strikes with different values in the same second survive; two with fully equal values cannot be distinguished from a repeated datagram and remain one row. Existing rows, including ordinal zero, are never replaced.
- `weather.station` / `weather.device`: at each drain start the receiver inserts, if absent, station `home` (site `local`) plus device `hub` and `tempest` (`tempest-2`, … for further serials) from the Secret, valid from 2020-01-01. Serials live only in `device.private_id`.
- `public_api.observations`: non-status families with public aliases. A value is shown only when its row is `valid` and the field is not listed in `invalid`; otherwise it is null. Future-timestamp rows (more than `future_seconds` after receipt) are stored with `valid=false`.

Rain: `obs_st`/`obs_sky` `precip_accumulated` is the amount over the 60 s ending at `source_ts`. `wind_avg` covers the report interval ending at `source_ts`. Other fields are instantaneous samples (`Row.support` in `weather.telemetry.parse`).

## Coverage and gaps

Gaps come from `source_ts` on the family tables, never from a per-receipt scan. For example, gaps over 90 s in `obs_st` during the last day:

```sql
SELECT prev, source_ts, source_ts - prev AS gap FROM (
  SELECT source_ts, lag(source_ts) OVER (ORDER BY source_ts) AS prev
  FROM weather.obs_st WHERE source_ts > now() - interval '1 day') s
WHERE source_ts - prev > interval '90 seconds';
```

`weather_telemetry_last_packet_age_seconds{family}` is the receive age of the newest packet in this process; replay never freshens it.

## Receiver reschedule

The Deployment is `Recreate` with one replica, and the spool PVC is RWO with a local owner lock, so only one receiver ever writes. A normal restart leaves a short gap, visible as a `source_ts` gap; nothing on the hub buffers it. This is not a node-loss recovery bound. Pending spool rows survive the restart and drain under their original receipt IDs. Use at least 40 s termination grace so the drain's bounded transaction finishes.

`terminationGracePeriodSeconds` is 45. On node loss, Kubernetes waits for the node's eviction timeout (about 5 minutes) before rescheduling. When the physical host still answers, automatic fencing can confirm the old node is stopped so Longhorn can safely detach and reattach the RWO volume. Expect a gap of several minutes, including fencing, scheduling and mounting, rather than 1–2 minutes. Only the eligible trunk workers can host the pod; if none is available, the receiver stays Pending. `kubectl --context <context> -n weather rollout restart deploy/tempest-receiver` at commissioning left a 12 s `rapid_wind` gap and no `obs_st` gap beyond its 60 s cadence. The new pod drained the one receipt the old pod had left pending, and the spool returned to 0.

Whole-host loss is different: if the host cannot be reached, safe release waits for a person to confirm physical power-off and for the infrastructure operator to release the old writer and volume. Recovery has no bounded time before that confirmation. Do not force-detach the volume or start a second writer to shorten the gap. The collectors have the same fencing distinction; see [collector placement and recovery](capture.md#placement-and-recovery).

The receiver runs at priority `estate-production`. Its readings cannot be collected again and only the labelled workers can host it, so when the eligible worker is full (the other one cordoned or down) it preempts lower-priority pods instead of waiting. A Pending receiver with `Insufficient memory` means nothing lower-priority could make room: free memory on the eligible worker.

## Spool full

Each datagram is one SQLite WAL/`synchronous=FULL` commit. `/ready` fails at 85% of usable capacity (warning at 70%), and at the limit new datagrams are dropped and counted as `weather_telemetry_capacity_loss_total`; pending rows are never overwritten. A full spool means the drain is not committing: fix the database path (next section). Do not delete, vacuum or force-open the spool.

A row that cannot be decoded (checksum or type mismatch) is moved alone to a `quarantine/row-*` file and counted in `weather_telemetry_spool_quarantined_rows_total` (one receipt removed from active draining, with its payload evidence retained); draining continues. At startup, only proven corruption in an existing generation moves the whole `active/` directory intact to `quarantine/<id>/`, starts a new generation, and increments `weather_telemetry_spool_unreadable_generations_total`. Evidence is a SQLite error whose primary code is `SQLITE_CORRUPT` or `SQLITE_NOTADB`, or a non-`ok` `quick_check` confirmed on a fresh connection after reading the database and any WAL file to the end. A check result that reports a storage error code fails startup instead: SQLite can return I/O failures as diagnostic rows. A failure opening the replacement generation ends startup rather than repeatedly quarantining new generations. Quarantined files do not count against capacity; keep them for offline recovery through the storage owner.

Other startup storage errors, including I/O, cannot-open, read-only, full, busy or locked storage, and unavailable WAL mode, fail startup with `SpoolError` and leave `active/` in place. The connection and owner lock close so a later start can retry, including after an incomplete first initialization. A persistent fault intentionally leaves the receiver restarting instead of starting with an empty spool. Check volume attachment, mount writability, free space and competing access with the storage owner; restore access without deleting, moving or replacing the spool. Once the fault clears, the original receipt IDs and bytes drain. Confirm advancing received, spooled and committed counters, depth 0, and no new unreadable generations. `WeatherTempestPacketsStale`, `WeatherTelemetryDrainBehind` and `KubeContainerRestartLoop` expose a prolonged failure.

## Drain errors

Row quarantine is retryable in the same receiver process. Before removing an
undecodable SQLite row, the drain flushes its evidence to a quarantine file. If a
previous attempt left an identical file, the retry verifies and syncs that copy;
a different or partly written file is preserved and a numbered sibling holds
the complete bytes. Depth, pending bytes and the quarantined-row counter change
only after the SQLite delete commits, once per row. A failed file write, sync
or delete leaves the row pending and increments the existing drain-error counter;
the next batch retries without requiring a restart. Preserve all quarantine
files for recovery, including partial copies.

For a BLOB datagram, the receiver counts the payload length plus 256 bytes
even if the stored count is damaged. Before draining a valid receipt it repairs
the count and normalizes any parseable UUID to its canonical spelling. Each
repaired row logs `spool_metadata_repaired`. The UUID and payload stay the same
on replay. Check that committed receipts advance and pending bytes return to
zero once the backlog drains.

Undecodable metadata sends only the affected row to quarantine. For a BLOB,
keep the original receipt ID bytes in `row-*.receipt-id` alongside the raw
`row-*.bin`. Group copies by receiver incarnation and sequence. The two files
can have different retry suffixes after a partial write. Inspect all copies
before recovery, since the ID itself may be damaged.

### Recovering a type-corrupted spool payload

BLOB payloads still use `row-*.bin`, byte for byte, with no header. Other SQLite
storage classes use `row-*.sqlite-value.json`: an ASCII JSON object with
`version: 1`, `sqlite_type`, and `value`. The storage class comes from SQLite's
`typeof(raw)`, not a guessed Python type. The encodings of `value` are:

| `sqlite_type` | Encoding | Recover from a parsed JSON object `e` in Python |
| --- | --- | --- |
| `text` | Hexadecimal bytes from SQLite `CAST(raw AS BLOB)` | `bytes.fromhex(e["value"])` |
| `integer` | Signed decimal string | `int(e["value"])` |
| `real` | Python hexadecimal float string (including infinity) | `float.fromhex(e["value"])` |
| `null` | JSON null | `None` |

TEXT bytes are preserved without UTF-8 decoding, including invalid UTF-8 and
embedded NULs. They reflect the database's text encoding (`PRAGMA encoding`;
new spools use UTF-8). Numeric values retain their SQLite value, not a guessed
original datagram spelling. A non-BLOB value is evidence of a damaged receipt,
not necessarily a recoverable weather packet.

Work on a verified copy with the storage owner; keep the original files. Check
the JSON version and type before decoding. To reconstruct TEXT in a separate
SQLite recovery database with the same text encoding, bind the recovered bytes
to `CAST(? AS TEXT)`; bind the recovered integer, float or `None` normally. Do
not insert recovered values into the active spool or publish them automatically.
The file name identifies the quarantining process and sequence, not the original
receipt UUID. A restart after a failed delete can leave another complete copy;
keep both until recovery has reconciled them.

The file is flushed and fsynced, then both quarantine and spool directories are
fsynced, before the SQLite delete commits. A failed preservation or delete raises
`weather_telemetry_drain_errors_total` and retains the pending row; storage recovery
allows the retry and later receipts to drain. This counter counts failed attempts,
not lost values. `weather_telemetry_spool_quarantined_rows_total` increments only
after a successful delete; it counts rows, not files or retries. Both counters
reset with the process. No new metric labels contain payloads or SQLite values.

Roll back by reverting the image-pin commit, retaining every spool and quarantine
file. The old image can run alongside the new quarantine files: it does not read
or rewrite them. It still has the old non-BLOB quarantine defect, so do not use a
rollback as a recovery procedure for pending type-corrupted rows.

The drain sends up to 128 receipts per transaction and acknowledges (deletes) spool rows only after the CNPG commit returns. Each receipt runs in its own SAVEPOINT: a receipt that fails deterministically (parser or data error) is stored raw-only as `parse_state='quarantined'`, `parse_reason='drain_failed'` (or its admission reason, such as `missing_hub_identity`), counted in `weather_telemetry_drain_quarantined_total`, and the batch continues. Connection loss, deadlock or serialization failure, resource exhaustion, statement or lock timeout, and missing privileges (SQLSTATE classes 08, 40, 53, 57, codes 42501 and 55P03) are not the receipt's fault: they fail the whole batch, nothing is acknowledged, and the spool retries it. Counters advance only after the commit.

### Transaction deadlines and large observation packets

If the drain's 30-second deadline expires after reading a batch, nothing is
acknowledged and the next attempt takes at most half as many receipts (minimum one).
Uncommitted work rolls back; if the commit outcome is uncertain, replay uses the
same receipt IDs and deduplicates any work that did commit.
Further deadline expirations reduce it again. Successful commits keep the reduced
size until a batch read finds the spool empty; then the maximum returns to 128.
This lets a backlog of multi-row packets make progress without repeatedly retrying
the same oversized transaction. The adaptation is process-local and starts fresh
after a restart.

The existing 4 KiB admission limit is unchanged. Every observation row in an
admitted packet is still parsed for projection, including delayed multi-row packets;
the drain never splits or truncates a receipt. Raw bytes and receipt IDs are kept
through rollback and replay. A deadline alone never quarantines a packet. If even
one receipt cannot finish, it remains pending: investigate database latency and
availability rather than deleting data or repeatedly restarting the receiver.

Each expired deadline increments the existing, label-free
`weather_telemetry_drain_errors_total`. No new quarantine reason or label is added.
Check that `weather_telemetry_committed_total` resumes advancing, spool depth and
drain lag fall, and later observations appear publicly. `WeatherTelemetryDrainBehind`
covers a sustained backlog. An unrelated connection timeout or external cancellation
does not change the batch size. Roll back the behavior by reverting the image-pin
commit; retained receipts remain recoverable.

### Drain signals and recovery

- `weather_telemetry_drain_errors_total` rising with a growing `weather_telemetry_spool_depth` and `weather_telemetry_drain_lag_seconds`: the database may be unreachable, rejecting the ingest role, or too slow for the batch's work. Leave the receiver running; it retries the same receipt IDs, using smaller batches after its own deadline expires. Recovery is complete when the spool depth is 0 and the receipt counts in CNPG match.
- `weather_telemetry_drain_quarantined_total` rising: a code or schema defect rejects some receipts. Their raw bytes are kept and the spool keeps emptying, but their typed rows are missing until the cause is fixed and `reproject` runs (below). Recovered receipts keep `parse_state='quarantined'`, because the ingest role cannot update receipts.
- `weather_telemetry_unprojected_total` rising: rows have no matching device (Secret serials and `weather.device` disagree) or no valid source time. Raw receipts are kept.
- After fixing the cause, rebuild typed rows from retained raw bytes inside the receiver pod:

  ```sh
  weather tempest-receiver reproject --since 2026-10-24T00:00Z
  ```

  It seeds devices from the Secret, re-parses every receipt received since that time (except `missing_hub_identity`) in pages along the `(received_at, id)` btree, and inserts missing rows with `ON CONFLICT DO NOTHING`. Existing rows are never changed, so running it twice is safe.

  For strike recovery, first compare the number of distinct parsed strike
  `(device, source timestamp, canonical values)` tuples in the retained receipts
  with the family rows. Count duplicate datagrams separately; they do not represent
  recoverable extra strikes. Start with a short recent period and monitor receiver
  memory, `weather_telemetry_drain_lag_seconds`, spool depth and committed receipts
  while replay runs. The command parses **every** receipt since the chosen time,
  not only strikes. If the scan is heavy, work backward through successively older
  `--since` values; already projected ranges remain idempotent. Then replay from
  the first retained receipt, and compare the raw and projected strike counts
  again. Repeat a short period and confirm zero new rows.

  Live drain and replay may encounter receipts in different orders or concurrently.
  The strike insert retries an ordinal conflict against a fresh READ COMMITTED
  snapshot, checking values again before allocating another ordinal. The assigned
  ordinal is not event order; consumers use the row ID and source timestamp.
  Opposite-order batches spanning several timestamps can still deadlock on their
  inserted rows. The live drain rolls back and retries its batch; replay reports
  failure and rolls back its current page. Rerun the same replay command: earlier
  committed pages deduplicate and the rolled-back page is retried. Never remove
  rows or receipts to resolve that conflict.
  Roll back an image by reverting its pin commit; recovered strike rows are valid
  data and stay in place.

## Clock offset

Rows are keyed by the hub's `source_ts`; the receive time is the node clock. Node time sync (chrony) belongs to the node owner (`<private-node-repository>`). A source time more than `future_seconds` ahead of the receive time is stored invalid (`future_timestamp`) and hidden publicly. Compare `telemetry_receipt.received_at` with `source_ts` on recent `rapid_wind` rows (join on `receipt_id`) to measure the offset; a steady offset of more than a few seconds means one of the clocks is wrong, and it also shifts the public embargo and capture timing that use node time. At commissioning on `<receiver-node-b>`, receive minus source time was 0.14–0.93 s (median 0.34 s): the hub's whole-second timestamps plus delivery latency.
