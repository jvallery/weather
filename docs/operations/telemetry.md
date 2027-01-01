# Telemetry alerts

The slice-1 alert rules, kept outside this repository, link here. Each section names the signal and points to the runbook that owns the fix. Names in angle brackets stand for values kept outside this repository; see [private names](../runbooks/README.md#private-names).

## Public probe

`WeatherPublicProbeDown`: blackbox job `weather-probes`, `component="edge"`, failed to load `https://weather.vallery.net/` over TLS. Check the Argo Application and the web and api pods first, then have the externally maintained live edge routes, proxy and public tunnel checked. This repository's browser ingress fixture simulates the public routing contract; passing it does not establish live edge health. [Deploy](deploy.md#rollback-and-recovery) covers rollback; [public launch](public-launch.md) covers the edge checks.

## Current conditions

`WeatherCurrentConditionsStale`: `weather_current_conditions_age_seconds` is over 90 s while the receiver still reports fresh `obs_st` packets, or the metric is absent. Packets arrive but the API doesn't show them, so the fault is in the drain or the API, not the station. See [drain errors](tempest-ingest.md#drain-errors) and the API's [signals](api.md#signals) and [failure modes](api.md#failure-modes).

## Packet freshness

`WeatherTempestPacketsStale`: `weather_telemetry_last_packet_age_seconds{family="obs_st"}` is over 300 s, or absent. The receiver isn't getting station broadcasts. See [health checks](tempest-ingest.md#health-checks) and [receiver reschedule](tempest-ingest.md#receiver-reschedule). The hub itself is maintained outside this repository (`<private-hub-repository>`).

## Clock offset

`WeatherNodeClockOffset`: a GPU worker's clock is more than 0.5 s off, or unsynchronized. Node time sync belongs to the node owner (`<private-node-repository>`). Its effect on Weather is described in [clock offset](tempest-ingest.md#clock-offset).

## Imported history

Station history before the live receiver (first report 2026-10-24 20:39Z) is imported from the verdify-platform greenhouse controller's TimescaleDB (#167). It is pod `<history-source-pod>` in namespace `<history-source-namespace>`, table `<history-source-table>`, and holds this Tempest's outdoor readings from 2025-10-23 in US units. Imported rows live in `weather.obs_import`, one batch per month in `weather.import_batch`. Aggregate reads use `public_api.obs_st_history`, which shows them only before the first live report, so live data always wins. They carry `provenance = 'verdify-platform'` and no receipt. The live views `public_api.obs_st` and `rapid_wind`, current conditions and the raw export are unchanged.

- **What is imported.** Mapping and rules: `app/weather/importer/verdify.py`, tests in `app/tests/test_verdify_import.py`.
  - Temperature, humidity, station pressure, illuminance, solar radiation and UV come from every outdoor row that carries them. Before April 2026, light, solar and UV also came on their own two-minute rows.
  - Each Tempest row's rapid-wind sample (`wind_speed_mph`, `wind_direction_deg`) goes into the rapid-wind history (`family = 'rapid_wind'`, `public_api.rapid_wind_history`). It is held at most 6 s, like a live 3 s sample.
  - Averaged wind, gust, lull and direction come only from Tempest rows (`wind_speed_avg_mph` present).
  - Rain and lightning come only from Tempest rows that also carry `precip_intensity_in_h`. Home Assistant poll rows put a rate in `precip_in`.
  - Out-of-range values are dropped, never clamped.
- **Other source tables.**
  - `public.weather_station` (2026-03-23 to 05-22) holds 891 more Tempest reports at timestamps not in `climate`. Import it by adding `IMPORT_TABLE=weather_station` to the command below, for `2026-03 2026-05`.
  - `climate` keeps 365 days (TimescaleDB `drop_after`), so raw readings before 2025-10-23 are gone at the source. `daily_summary` has outdoor min/max back to 2025-08-05; those are derived daily extremes, not observations, and are not imported.
  - Not weather observations: `observations` (plant health), `image_observations` (greenhouse images) and `weather_forecast` (forecasts).
  - 4 `climate` rows are left out: 3 poll-row wind averages and 1 rain rate. None is a report value.
- **Coverage.** The source reported every 1 to 5 minutes, so each imported reading is held up to `cap_seconds` (600 s). Live readings keep the registry's two-interval cap. Rain exists only for minutes the station reported, so imported rain coverage is low by design: an unreported minute is a gap, never zero.
- **Run or re-run.** `IMPORT_SOURCE_NAMESPACE=<history-source-namespace> IMPORT_SOURCE_POD=<history-source-pod> scripts/import_verdify_history.sh 2025-10 2026-10` handles one month per batch:
  1. A read-only `COPY` out of `<history-source-database>`, using the owner role in a read-only transaction. Run it with no new credentials or network policy.
  2. The transform in the weather app pod.
  3. One transaction into the database that the app pod uses, `weather-pg` or its replacement after a recovery.

  It needs the app image with `weather.importer` (0016 or later). A rerun inserts nothing. On a conflict over (source, family, source_ts), a row only gains keys it lacks and no value is overwritten; the batch records the rest as duplicates. `outdoor_illuminance` (a second entity for the same Tempest illuminance) fills minutes `outdoor_lux` lacks: 1,423 rows plus 5 merged.
- **Check.** `SELECT source_start, source_rows, inserted_rows, overlap_rows, duplicate_rows, state FROM weather.import_batch ORDER BY source_start`. Per day, `count(*)` in `weather.obs_import` equals the source's outdoor rows that carried a valid reading, less any overlap with live. `/api/v1/weather/aggregates` and the almanac return an `imported` range (the pages show the history without a label, at Jason's request, 2026-10-28).
- **When an import breaks off.** Nothing of that month is imported, and the script ends with an error: the load needs the line with which the source confirms the end of its export. Run the month again. A batch recorded as `complete` by a script from before this check (2027-01-01) has no such proof: compare its day counts with the source as above before you rely on it.
- **Roll back a batch.** This deletes imported readings, so it needs Jason's decision line first. Live `obs_st` is never touched.
  1. Check the copy first. The source may no longer have the month: it drops readings after 365 days. Export the batch (`COPY (SELECT * FROM weather.obs_import WHERE batch_id = '<id>') TO STDOUT WITH (FORMAT csv, HEADER true)`) to private storage and count its rows. Without that copy, stop.
  2. Run this as the migrator. It refuses a rollback that is unclear: a later import that fills a missing value leaves the first batch's id on the row, so after a fill the rows of either batch hold values of both. Which of two batches was first does not matter: `started_at` is no proof of the order in which they wrote.

     ```sql
     BEGIN;
     LOCK TABLE weather.import_batch IN SHARE ROW EXCLUSIVE MODE;
     DO $$
     DECLARE
       b weather.import_batch;
       removed integer;
     BEGIN
       SELECT * INTO b FROM weather.import_batch WHERE id = '<id>' AND state = 'complete';
       IF NOT FOUND THEN
         RAISE EXCEPTION 'no complete batch has this id';
       END IF;
       -- Rows that were neither inserted, nor live already, nor duplicates filled an existing row.
       IF EXISTS (SELECT 1 FROM weather.import_batch o
                  WHERE o.source = b.source AND o.source_start < b.source_end
                    AND o.source_end > b.source_start
                    AND (o.source_rows - o.inserted_rows - o.overlap_rows - o.duplicate_rows)
                        IS DISTINCT FROM 0) THEN
         RAISE EXCEPTION 'unclear: a batch of the same months filled rows that another one inserted';
       END IF;
       DELETE FROM weather.obs_import WHERE batch_id = b.id;
       GET DIAGNOSTICS removed = ROW_COUNT;
       IF removed <> b.inserted_rows THEN
         RAISE EXCEPTION 'unclear: the batch inserted % rows and % carry its id', b.inserted_rows, removed;
       END IF;
       UPDATE weather.import_batch SET state = 'rolled_back' WHERE id = b.id;
     END $$;
     COMMIT;
     ```

  3. After a refusal nothing has changed. Keep the rows and correct single values against the exported copy, or leave them. Do not delete by batch id. The five rows that `outdoor_illuminance` filled make their months unclear for good.
