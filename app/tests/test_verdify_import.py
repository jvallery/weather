# SPDX-License-Identifier: MIT
"""#167: verdify-platform climate rows become obs_st values in canonical units, never guessed.

The tests at the end run scripts/import_verdify_history.sh itself against the CI database."""

import asyncio
import csv
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine
from weather.db.models import metadata
from weather.importer import verdify

ROOT = Path(__file__).resolve().parents[2]

SAMPLE = Path(__file__).parent / "fixtures" / "verdify_climate_sample.csv"


def sample() -> list[dict[str, str]]:
    with SAMPLE.open() as handle:
        return list(csv.DictReader(handle))


def test_a_tempest_row_converts_to_the_live_values() -> None:
    """The 18:00 report, as the live receiver stored it (8.11 °C, 0.41/0.61/0.06 m/s, 243°)."""
    values = verdify.transform(sample()[0])
    assert values == {
        "air_temperature": 8.11,
        "relative_humidity": 76.8,
        "station_pressure": 848.77,
        "illuminance": 47193,
        "solar_radiation": 393,
        "uv": 2.63,
        "wind_avg": 0.41,
        "wind_direction": 243,
        "wind_gust": 0.61,
        "wind_lull": 0.06,
        "precip_accumulated": 0.0,
        "lightning_strike_count": 0,
        "lightning_strike_avg_distance": 0.0,
    }


def test_a_poll_row_keeps_only_its_repeated_scalars() -> None:
    """A Home Assistant poll row: its wind and rain columns are not the report's values."""
    values = verdify.transform(sample()[1])
    assert set(values) == {
        "air_temperature",
        "relative_humidity",
        "station_pressure",
        "illuminance",
        "solar_radiation",
        "uv",
    }


def test_rain_and_lightning_convert_from_inches_and_miles() -> None:
    values = verdify.transform(sample()[2])
    # 0.000328661 in in the report minute is the live receiver's 0.008348 mm.
    assert values["precip_accumulated"] == pytest.approx(0.008348, abs=1e-6)
    assert values["lightning_strike_count"] == 3
    assert values["lightning_strike_avg_distance"] == pytest.approx(12.1)
    assert values["air_temperature"] == pytest.approx(7.0)
    assert values["wind_avg"] == pytest.approx(0.94)


def test_a_report_without_rain_fields_has_no_rain_and_a_missing_value_is_never_zero() -> None:
    winter = verdify.transform(sample()[3])
    assert "precip_accumulated" not in winter and "lightning_strike_count" not in winter
    assert winter["air_temperature"] == pytest.approx(-2.0)
    assert winter["wind_gust"] == pytest.approx(2.73)
    assert "air_temperature" not in verdify.transform(sample()[4])


def test_out_of_range_values_are_dropped_not_clamped() -> None:
    values = verdify.transform(sample()[5])
    for key in ("air_temperature", "relative_humidity", "station_pressure", "illuminance"):
        assert key not in values
    assert "wind_avg" not in values and "wind_direction" not in values
    assert values["wind_gust"] == 0.0


def test_loader_rows_are_utc_instants_with_the_import_cap() -> None:
    out = io.StringIO()
    with SAMPLE.open() as handle:
        assert verdify.main(handle, out) == 0
    loaded = list(csv.reader(io.StringIO(out.getvalue())))
    reports = [row for row in loaded if row[0] == "obs_st"]
    # Every sample row with a valid reading, including the light-only row.
    assert len(reports) == 7
    family, at, values, cap = reports[0]
    assert at == "2026-10-26T18:00:07.099546+00:00"
    assert json.loads(values)["air_temperature"] == 8.11
    assert cap == str(verdify.CAP_SECONDS)
    with pytest.raises(ValueError):
        verdify.instant("2026-10-26 18:00:07")


def test_rapid_wind_comes_only_from_tempest_rows() -> None:
    rows = sample()
    # The 18:00 Tempest row's 3 s sample (0.02 mph from 310 degrees), held at most 6 s.
    assert verdify.rapid(rows[0]) == {"wind_speed": 0.01, "wind_direction": 310}
    # A poll row's wind columns hold the lagged average, not a sample.
    assert verdify.rapid(rows[1]) == {}
    out = io.StringIO()
    with SAMPLE.open() as handle:
        verdify.main(handle, out)
    samples = [row for row in csv.reader(io.StringIO(out.getvalue())) if row[0] == "rapid_wind"]
    assert [row[1][:19] for row in samples] == [
        "2026-10-26T18:00:07",
        "2026-10-26T08:00:05",
        "2025-11-03T06:10:00",
    ]
    assert all(row[3] == str(verdify.RAPID_CAP_SECONDS) for row in samples)


def test_a_light_only_row_keeps_its_light_readings() -> None:
    values = verdify.transform(sample()[6])
    assert values == {"illuminance": 57965, "solar_radiation": 483, "uv": 1.44}


def test_the_fixture_carries_no_station_identity() -> None:
    text = SAMPLE.read_text().lower()
    for word in ("lat", "lon", "serial", "st-", "hub", "station_id"):
        assert word not in text


# scripts/import_verdify_history.sh and the rollback in docs/operations/telemetry.md ------------

integration = pytest.mark.integration
needs_ci = pytest.mark.skipif(
    os.environ.get("WEATHER_CI_IN_CLUSTER") != "1", reason="CI validation image required"
)
# Stands in for kubectl: each `exec` runs here, on the CI database. The source's output can be cut
# after CUT bytes; its exec then fails, which the readers behind it see as a normal end of input.
KUBECTL = r"""#!/usr/bin/env bash
set -euo pipefail
namespace=$4; shift 4
if [[ $1 == get ]]; then
  if [[ $* != *cnpg* ]]; then echo pod/api
  elif [[ $* == *cnpg.io/cluster=weather-pg-new,* ]]; then echo pod/primary; fi
  exit
fi
while [[ $1 != -- ]]; do pod=$1; shift; [[ $pod != pod/* ]] || target=$pod; done
shift
if [[ $namespace == source ]]; then
  arguments=("${@//-d verdify/-d $PGDATABASE}")
  if [[ -n ${CUT:-} ]]; then
    "${arguments[@]}" | head -c "$CUT"
    exit 1
  fi
  exec "${arguments[@]}"
fi
if [[ $target == pod/primary ]]; then exec "${@/#weather/$PGDATABASE}"; fi
shift
exec "$PYTHON" "$@"
"""
SOURCE_COLUMNS = (
    "outdoor_temp_f,outdoor_rh_pct,pressure_hpa,outdoor_lux,outdoor_illuminance,"
    "solar_irradiance_w_m2,uv_index,wind_speed_avg_mph,wind_direction_avg_deg,wind_gust_mph,"
    "wind_lull_mph,precip_in,precip_intensity_in_h,lightning_count,lightning_avg_dist_mi,"
    "wind_speed_mph,wind_direction_deg"
)


def sql(statement: str, **values: object) -> list[tuple]:
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    socket = Path(str(url.query.get("host", "")))
    if url.database != "weather_ci" or not socket.parent.name.startswith("weather-schema-ci."):
        pytest.fail("Integration requires its disposable socket-only database")

    async def run() -> list[tuple]:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                result = await connection.execute(text(statement), values)
                return [tuple(row) for row in result] if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def source(tmp_path: Path):
    """Three reports in the source table, and `load(cut)`, which runs the import script."""
    sql("TRUNCATE TABLE " + ",".join(f"weather.{t.name}" for t in metadata.sorted_tables))
    sql("DROP TABLE IF EXISTS public.climate")
    columns = ",".join(f"{name} double precision" for name in SOURCE_COLUMNS.split(","))
    sql(f"CREATE TABLE public.climate (ts timestamptz PRIMARY KEY, {columns})")
    sql("""INSERT INTO public.climate(ts,outdoor_temp_f,outdoor_rh_pct)
           SELECT timestamptz '2026-03-01 00:00:00+00' + n * interval '1 minute', 50 + n, 40
           FROM generate_series(1,3) n""")
    stub = tmp_path / "kubectl"
    stub.write_text(KUBECTL)
    stub.chmod(0o755)
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "PYTHON": sys.executable,
        "PYTHONPATH": str(ROOT / "app"),
        # As after a recovery: the application uses a replacement of weather-pg.
        "DATABASE_HOST": "weather-pg-new-rw",
        "PGHOST": str(url.query["host"]),
        "PGUSER": "postgres",
        "POSTGRES_USER": "postgres",
        "PGDATABASE": "weather_ci",
        "IMPORT_SOURCE_NAMESPACE": "source",
        "IMPORT_SOURCE_POD": "source-0",
    }

    def load(cut: int | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(ROOT / "scripts/import_verdify_history.sh"), "2026-03", "2026-03"],
            env={**environment, "CUT": "" if cut is None else str(cut)},
            capture_output=True,
            text=True,
            timeout=120,
        )

    yield load
    sql("DROP TABLE public.climate")


def exported() -> str:
    """What the source sends for the month, without the line that confirms its end."""
    query = verdify.EXPORT_SQL.format(start="2026-03-01T00:00:00Z", end="2026-04-01T00:00:00Z")
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    command = ["psql", "-h", str(url.query["host"]), "-U", "postgres", "-d", "weather_ci"]
    return subprocess.run(
        [*command, "-Xqc", query], capture_output=True, text=True, check=True
    ).stdout


def readings() -> list[tuple]:
    return sql('SELECT source_ts,"values" FROM weather.obs_import ORDER BY source_ts')


@integration
@needs_ci
def test_interrupted_export_is_never_complete(source) -> None:
    whole = exported()
    lines = whole.splitlines(keepends=True)
    assert len(lines) == 4
    cuts = {
        "after valid rows": len("".join(lines[:3])),
        "in the last row": len(whole) - 10,
        "before its last line end": len(whole) - 1,
        "after the last row, unconfirmed": len(whole),
        "in the confirmation": len(whole) + 3,
        "before the first row": len(lines[0]),
        "before anything": 0,
    }
    for where, cut in cuts.items():
        result = source(cut)
        assert result.returncode != 0, where
        assert sql("SELECT state FROM weather.import_batch") == [], where
        assert readings() == [], where
    # The same month, run again, is whole.
    result = source()
    assert result.returncode == 0, result.stderr
    assert sql("SELECT state,source_rows,inserted_rows FROM weather.import_batch") == [
        ("complete", 3, 3)
    ]
    assert len(readings()) == 3


@integration
@needs_ci
def test_a_lost_confirmation_from_the_transform_loads_nothing(source, tmp_path: Path) -> None:
    """The stream can also break between the transform and the load, and still end normally."""
    stub = tmp_path / "kubectl"
    stub.write_text(KUBECTL.replace('exec "$PYTHON" "$@"', '"$PYTHON" "$@" | head -n ${ROWS:-3}'))
    result = source()
    assert result.returncode != 0
    assert "did not arrive whole" in result.stderr
    assert sql("SELECT count(*) FROM weather.import_batch") == [(0,)]


def rollback(batch: str) -> subprocess.CompletedProcess[str]:
    """The statements of the runbook, as written."""
    page = (ROOT / "docs/operations/telemetry.md").read_text()
    (statements,) = re.findall(r"```sql\n *(BEGIN;.*?COMMIT;)", page, re.S)
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    command = ["psql", "-h", str(url.query["host"]), "-U", "weather_migrator", "-d", "weather_ci"]
    return subprocess.run(
        [*command, "-Xq", "-v", "ON_ERROR_STOP=1"],
        input=statements.replace("<id>", batch),
        capture_output=True,
        text=True,
    )


@integration
@needs_ci
def test_a_retry_changes_nothing_and_an_unclear_rollback_is_refused(source) -> None:
    assert source().returncode == 0
    before = readings()
    assert source().returncode == 0
    assert readings() == before
    batches = "SELECT CAST(id AS text),inserted_rows,duplicate_rows FROM weather.import_batch"
    (first, *one), (retry, *two) = sql(batches + " ORDER BY started_at")
    assert (one, two) == ([3, 0], [0, 3])
    # The source gains a value for a row of the first batch, and a row of its own.
    sql("UPDATE public.climate SET pressure_hpa=850 WHERE ts='2026-03-01 00:01:00+00'")
    sql("INSERT INTO public.climate(ts,outdoor_temp_f) VALUES('2026-03-01 00:09:00+00',60)")
    assert source().returncode == 0
    filled = readings()
    assert len(filled) == 4 and filled[0][1]["station_pressure"] == 850
    (fill,) = {row[0] for row in sql(batches)} - {first, retry}
    # The filled row carries the first batch's id: neither batch can go without the other's values.
    for batch in (first, fill):
        result = rollback(batch)
        assert result.returncode != 0
        assert "unclear" in result.stderr
        assert readings() == filled
    assert sql("SELECT DISTINCT state FROM weather.import_batch") == [("complete",)]
    # Also when the batch that filled the row says that it started first.
    sql(
        "UPDATE weather.import_batch SET started_at=started_at - interval '1 day' "
        f"WHERE id='{fill}'"
    )
    assert "unclear" in rollback(first).stderr
    assert readings() == filled
    # An id that names no complete batch is refused as well.
    assert rollback("00000000-0000-0000-0000-000000000000").returncode != 0


@integration
@needs_ci
def test_a_clear_rollback_removes_its_own_rows_only(source) -> None:
    assert source().returncode == 0
    sql("INSERT INTO public.climate(ts,outdoor_temp_f) VALUES('2026-03-01 00:09:00+00',60)")
    before = readings()
    assert source().returncode == 0
    ((second,),) = sql(
        "SELECT CAST(id AS text) FROM weather.import_batch ORDER BY started_at DESC LIMIT 1"
    )
    result = rollback(second)
    assert result.returncode == 0, result.stderr
    assert readings() == before
    assert rollback(second).returncode != 0  # Once only.
