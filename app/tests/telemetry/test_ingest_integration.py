# SPDX-License-Identifier: MIT
"""Postgres, outage and abrupt-process tests; the CI validation image only."""

import asyncio
import json
import os
import subprocess
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from weather.telemetry import drain as drain_module
from weather.telemetry.drain import Drain, reproject, seed
from weather.telemetry.parse import MAX_DATAGRAM_BYTES
from weather.telemetry.receiver import AdmissionConfig, Datagram, Receiver
from weather.telemetry.spool import Receipt, Spool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("WEATHER_CI_IN_CLUSTER") != "1", reason="CI validation image required"
    ),
]

ST_ROW = [1700000000, 0.1, 0.2, 0.3, 90, 3, 1000, 20, 50, 100, 1, 50, 0, 0, 10, 2, 2.5, 1]
HUB, DEVICES = "SYNTHETIC-HUB", frozenset({"SYNTHETIC-ST"})
RECEIVED_NS = 1700000001000000000
CONTRACT = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/contracts/telemetry-vectors.json").read_text()
)


def engine(role: str = "postgres") -> AsyncEngine:
    if os.environ.get("WEATHER_CI_IN_CLUSTER") != "1":
        pytest.fail("Cluster-only telemetry integration")
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"]).set(username=role)
    path = Path(str(url.query.get("host", "")))
    if (
        url.database != "weather_ci"
        or path.name != "socket"
        or not path.is_absolute()
        or not path.parent.name.startswith("weather-schema-ci.")
    ):
        pytest.fail("Disposable socket-only fixture required")
    return create_async_engine(url, echo=False, pool_size=2, max_overflow=0)


async def guard(db: AsyncEngine) -> None:
    async with db.connect() as connection:
        row = (
            await connection.execute(
                text("""
            SELECT current_database(),current_setting('server_version_num')::integer,
                   current_setting('weather.integration_test',true),inet_server_addr()
        """)
            )
        ).one()
        assert tuple(row) == (
            "weather_ci",
            int(os.environ["WEATHER_CI_PG_VERSION_NUM"]),
            "on",
            None,
        )


@pytest.fixture(autouse=True)
def isolated_telemetry() -> None:
    async def prepare() -> None:
        db = engine()
        try:
            await guard(db)
            async with db.begin() as c:
                from weather.db.models import metadata

                tables = ",".join("weather." + t.name for t in metadata.sorted_tables)
                await c.execute(text("TRUNCATE TABLE " + tables + " CASCADE"))
        finally:
            await db.dispose()

    asyncio.run(prepare())


def payload(family: str = "rapid_wind", **kwargs: Any) -> bytes:
    body = {"serial_number": "SYNTHETIC-ST", "hub_sn": HUB, "type": family, **kwargs}
    if family == "rapid_wind" and "ob" not in body:
        body["ob"] = [1700000000, 2.3, 128]
    return json.dumps(body).encode()


def append(spool: Spool, raw: bytes, **kwargs: Any) -> Receipt:
    r = Receipt.create(raw, spool.incarnation, RECEIVED_NS, **kwargs)
    assert spool.append(r)
    return r


def seeded(spool: Spool, db: AsyncEngine) -> Drain:
    return Drain(spool, db, 120, HUB, DEVICES)


async def scalar(db: AsyncEngine, sql: str) -> Any:
    async with db.connect() as c:
        return (await c.execute(text(sql))).scalar_one()


async def counts(db: AsyncEngine, family: str = "rapid_wind") -> tuple[int, int]:
    async with db.connect() as c:
        return tuple(
            (
                await c.execute(
                    text(f"""
            SELECT (SELECT count(*) FROM weather.telemetry_receipt),
                   (SELECT count(*) FROM weather.{family})
        """)
                )
            ).one()
        )  # type: ignore[return-value]


async def source_epochs(db: AsyncEngine) -> list[int]:
    async with db.connect() as c:
        return list(
            (
                await c.execute(
                    text("""
            SELECT extract(epoch FROM source_ts)::bigint FROM weather.rapid_wind
            ORDER BY source_ts
        """)
                )
            )
            .scalars()
            .all()
        )


async def postgres_vector(vector: dict[str, Any], tmp_path: Path) -> None:
    db = engine("weather_ingest")
    spool = Spool(tmp_path / "spool", 1 << 20)
    data, expect = vector["input"], vector["expect"]
    try:
        drain = seeded(spool, db)
        if vector["id"] == "T01":
            for _ in range(data["deliveries"]):
                append(spool, json.dumps(data["packet"]).encode())
            assert await drain.once() == data["deliveries"], drain.last_error_code
        elif vector["id"] == "T02":
            raw = json.dumps(data["packet"]).encode()
            receipt = append(spool, raw, receipt_id=uuid.UUID(data["receipt_id"]))
            # Commit returned, but the local acknowledgement was lost: replay the same ID.
            async with db.begin() as c:
                await seed(c, HUB, DEVICES)
                await drain._receipt(c, receipt, Counter())
            for _ in range(data["attempts"] - 1):
                assert spool.stats()["depth"] >= 1
                assert await drain.once() >= 1, drain.last_error_code
                assert spool.append(receipt)
            assert await drain.once() == 1
            assert spool.stats()["depth"] == 0
        else:
            stamps = data.get("arrival_source_epochs") or [s[0] for s in data["samples"]]
            first = [append(spool, payload(ob=[stamp, 2.3, 128])) for stamp in stamps][0]
            assert await drain.once() == len(stamps), drain.last_error_code
        receipts, rows = await counts(db)
        assert receipts == expect.get("raw_receipts", receipts)
        assert rows == expect.get("canonical_observations", rows)
        if "canonical_source_epochs" in expect:
            assert await source_epochs(db) == expect["canonical_source_epochs"]
            kept = await scalar(
                db,
                "SELECT receipt_id FROM weather.rapid_wind "
                "WHERE source_ts=to_timestamp(1700000000)",
            )
            assert (kept == first.id) is expect["first_row_kept"]
    finally:
        spool.close()
        await db.dispose()


@pytest.mark.parametrize(
    "vector",
    [pytest.param(v, id=v["id"]) for v in CONTRACT["vectors"] if v["suite"] == "integration"],
)
def test_integration_vector(vector: dict[str, Any], tmp_path: Path) -> None:
    asyncio.run(postgres_vector(vector, tmp_path))


def test_seed_is_idempotent_and_aliases_are_public(tmp_path: Path) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        try:
            for devices in (DEVICES, DEVICES, DEVICES | {"SYNTHETIC-ST-2"}):
                async with db.begin() as c:
                    await seed(c, HUB, devices)
            async with db.connect() as c:
                rows = (
                    await c.execute(text("SELECT alias,kind FROM weather.device ORDER BY alias"))
                ).all()
                assert [tuple(r) for r in rows] == [
                    ("hub", "hub"),
                    ("tempest", "tempest"),
                    ("tempest-2", "tempest"),
                ]
            assert await scalar(db, "SELECT count(*) FROM weather.station") == 1
        finally:
            await db.dispose()

    asyncio.run(check())


def test_all_rows_and_raw_quarantine(tmp_path: Path) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            later = [1700000060, *ST_ROW[1:]]
            append(spool, payload("obs_st", obs=[ST_ROW, [], later], future_field={"kept": True}))
            # The receiver rejects these; the drain still keeps raw bytes if one is spooled.
            malformed = [b'{"type":"rapid_wind","type":"obs_st"}', bytes.fromhex("fffe00")]
            for raw in malformed:
                append(spool, raw)
            append(spool, payload("synthetic_future_family", values=[1, None, 3]))
            append(spool, payload(), quarantine_reason="missing_hub_identity")
            drain = seeded(spool, db)
            assert await drain.once() == 5, drain.last_error_code
            assert await scalar(db, "SELECT count(*) FROM weather.obs_st") == 2
            assert await scalar(db, "SELECT count(*) FROM weather.rapid_wind") == 0
            assert drain.counts["unprojected"] == 1
            async with db.connect() as c:
                retained = (
                    await c.execute(
                        text("""
                    SELECT raw_bytes,parse_state,parse_reason FROM weather.telemetry_receipt
                    WHERE parse_state<>'parsed' ORDER BY parse_reason NULLS LAST
                """)
                    )
                ).all()
                assert [(r.parse_state, r.parse_reason) for r in retained] == [
                    ("quarantined", "duplicate_json_key"),
                    ("quarantined", "malformed_utf8"),
                    ("quarantined", "missing_hub_identity"),
                    ("unsupported", None),
                ]
                assert set(malformed) <= {r.raw_bytes for r in retained}
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_many_row_batch_makes_progress(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Expire real transactions at a SQL-work bound, independent of runner speed."""
    original_execute = AsyncConnection.execute
    original_timeout = asyncio.timeout
    statements = 0
    deadline: asyncio.Timeout | None = None

    def bounded_work_timeout(delay: float | None) -> asyncio.Timeout:
        nonlocal statements, deadline
        statements = 0
        deadline = original_timeout(delay)
        return deadline

    async def delayed_execute(
        connection: AsyncConnection, statement: Any, *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal statements
        sql = str(statement)
        if "FROM weather.device WHERE private_id" in sql or "INSERT INTO weather.obs_st" in sql:
            statements += 1
            if statements > 1200:
                # A wall-clock CI reproduction first confirmed repeated 30-second rollbacks.
                # Keep the regression fast: cancel through the real enclosing timeout after
                # two receipts' work, rather than raising an exception inside a SAVEPOINT.
                assert deadline is not None
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.Event().wait()
        return await original_execute(connection, statement, *args, **kwargs)

    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            raw = json.dumps(
                {
                    "serial_number": "SYNTHETIC-ST",
                    "hub_sn": HUB,
                    "type": "obs_st",
                    "obs": [[1700000000]] * 300,
                },
                separators=(",", ":"),
            ).encode()
            receiver = Receiver(AdmissionConfig(7, HUB, DEVICES), spool)
            receipts = []
            for _ in range(32):
                receipt = receiver.accept(Datagram(raw, 7, "192.0.2.1", 50222, RECEIVED_NS))
                assert receipt is not None
                receipts.append(receipt)
            later = append(spool, payload())
            drain = seeded(spool, db)
            attempts = []
            with monkeypatch.context() as patch:
                patch.setattr(
                    drain_module,
                    "asyncio",
                    SimpleNamespace(timeout=bounded_work_timeout, to_thread=asyncio.to_thread),
                )
                patch.setattr(AsyncConnection, "execute", delayed_execute)
                for _ in range(8):
                    drained = await drain.once()
                    attempts.append(drained)
                    if drained:
                        break
                    assert await counts(db) == (0, 0)
                    assert drain.counts["committed"] == drain.counts["projected"] == 0
                    assert [item.receipt.id for item in spool.batch()] == [
                        receipt.id for receipt in [*receipts, later]
                    ]
                assert attempts[0] == 0 and attempts[-1] > 0, attempts
                assert drain.counts["drain_errors"] == len(attempts) - 1
                reduced_size = drain.batch_size
                # An acknowledgement failure after a reduced batch commits must replay safely.
                def failed_ack(rows: object) -> None:
                    raise OSError("synthetic acknowledgement failure")

                with monkeypatch.context() as ack_patch:
                    ack_patch.setattr(spool, "acknowledge", failed_ack)
                    assert await drain.once() == 0
                committed = drain.counts["committed"]
                assert await drain.once() > 0
                assert drain.counts["committed"] == committed
                assert drain.counts["spool_ack_errors"] == 1
                for _ in range(33):
                    if not spool.stats()["depth"]:
                        break
                    assert await drain.once() > 0, drain.last_error_code
                    assert drain.batch_size == reduced_size
                assert spool.stats()["depth"] == 0
                assert await drain.once() == 0
                assert drain.batch_size == drain_module.MAX_BATCH_RECEIPTS
            assert await counts(db, "obs_st") == (33, 300)
            assert await counts(db) == (33, 1)
            assert drain.counts["committed"] == 33
            assert drain.counts["drain_quarantined"] == 0
            async with db.connect() as c:
                retained = dict(
                    (row.id, (row.raw_bytes, row.sha256))
                    for row in await c.execute(
                        text("SELECT id,raw_bytes,sha256 FROM weather.telemetry_receipt")
                    )
                )
            assert retained == {
                receipt.id: (receipt.raw, receipt.sha256) for receipt in [*receipts, later]
            }
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_maximum_datagram_of_complete_outage_rows_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            rows: list[list[int | float]] = []
            raw = b""
            while True:
                # A delayed packet containing minute observations, up to the byte admission cap.
                candidate = [*rows, [1700000000 - len(rows) * 60, *ST_ROW[1:]]]
                encoded = json.dumps(
                    json.loads(payload("obs_st", obs=candidate)), separators=(",", ":")
                ).encode()
                if len(encoded) > MAX_DATAGRAM_BYTES:
                    break
                rows, raw = candidate, encoded
            assert len(rows) > 1
            receipt = append(spool, raw)
            drain = seeded(spool, db)
            original_execute = AsyncConnection.execute
            deadlines: list[asyncio.Timeout] = []
            inserted = 0

            def capture_timeout(delay: float | None) -> asyncio.Timeout:
                deadlines.append(asyncio.timeout(delay))
                return deadlines[-1]

            async def interrupt_partial_projection(
                connection: AsyncConnection, statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                nonlocal inserted
                result = await original_execute(connection, statement, *args, **kwargs)
                if "INSERT INTO weather.obs_st" in str(statement):
                    inserted += 1
                    if inserted == 2:
                        deadlines[-1].reschedule(asyncio.get_running_loop().time())
                        await asyncio.Event().wait()
                return result

            with monkeypatch.context() as patch:
                patch.setattr(
                    drain_module,
                    "asyncio",
                    SimpleNamespace(timeout=capture_timeout, to_thread=asyncio.to_thread),
                )
                patch.setattr(AsyncConnection, "execute", interrupt_partial_projection)
                assert await drain.once() == 0
            assert inserted == 2 and deadlines[-1].expired()
            assert await counts(db, "obs_st") == (0, 0)
            assert [item.receipt for item in spool.batch()] == [receipt]
            assert drain.counts["committed"] == drain.counts["projected"] == 0
            assert drain.batch_size == 1
            assert await drain.once() == 1, drain.last_error_code
            assert await counts(db, "obs_st") == (1, len(rows))
            async with db.connect() as c:
                stored = (
                    await c.execute(
                        text(
                            'SELECT row_idx,receipt_id,source_ts,"values",quality '
                            'FROM weather.obs_st ORDER BY row_idx'
                        )
                    )
                ).all()
                retained = (
                    await c.execute(
                        text("SELECT raw_bytes,parse_state FROM weather.telemetry_receipt")
                    )
                ).one()
            assert retained.raw_bytes == raw and retained.parse_state == "parsed"
            for index, row in enumerate(stored):
                assert row.row_idx == index and row.receipt_id == receipt.id
                assert row.source_ts == datetime.fromtimestamp(rows[index][0], UTC)
                assert row.values["air_temperature"] == 20
                assert row.quality == {"valid": True, "reason": "valid", "invalid": []}
            assert drain.counts["drain_quarantined"] == drain.counts["unprojected"] == 0
            assert spool.stats()["depth"] == 0
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_one_receipt_raises_while_the_others_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = drain_module.project

    async def poisoned(db: Any, receipt_id: uuid.UUID, packet: Any, counts: Any) -> int:
        if packet.rows and packet.rows[0].source_ts == 1700000003:
            # Leave a partial write inside the SAVEPOINT, then fail deterministically.
            await original(db, receipt_id, packet, counts)
            raise RuntimeError("synthetic deterministic failure")
        return await original(db, receipt_id, packet, counts)

    original_store, failed = drain_module.store, []

    async def flaky(db: Any, receipt: Any, state: str, reason: str | None) -> bool:
        # The first store of an admission-quarantined receipt fails, sending it to the fallback.
        if reason == "missing_hub_identity" and not failed:
            failed.append(receipt.id)
            raise RuntimeError("synthetic store failure")
        return await original_store(db, receipt, state, reason)

    monkeypatch.setattr(drain_module, "project", poisoned)
    monkeypatch.setattr(drain_module, "store", flaky)

    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            for stamp in (1700000000, 1700000003, 1700000006):
                append(spool, payload(ob=[stamp, 2.3, 128]))
            raw = payload(ob=[1700000009, 2.3, 128])
            append(spool, raw, quarantine_reason="missing_hub_identity")
            drain = seeded(spool, db)
            assert await drain.once() == 4, drain.last_error_code
            assert spool.stats()["depth"] == 0 and drain.counts["drain_quarantined"] == 2
            assert drain.counts["committed"] == 4 and drain.counts["projected"] == 2
            assert await source_epochs(db) == [1700000000, 1700000006]
            async with db.connect() as c:
                reasons = (
                    (
                        await c.execute(
                            text("""
                    SELECT parse_reason FROM weather.telemetry_receipt
                    WHERE parse_state='quarantined' ORDER BY parse_reason
                """)
                        )
                    )
                    .scalars()
                    .all()
                )
            # The fallback keeps the admission reason, so reproject still never projects it.
            assert reasons == ["drain_failed", "missing_hub_identity"]
            # Once the defect is fixed, reproject recovers the quarantined receipt's row.
            monkeypatch.setattr(drain_module, "project", original)
            receipts, rows, _ = await reproject(db, datetime(2023, 1, 1, tzinfo=UTC))
            assert (receipts, rows) == (3, 1)
            assert await source_epochs(db) == [1700000000, 1700000003, 1700000006]
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_unseeded_device_then_reproject(tmp_path: Path) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            append(spool, payload())
            append(spool, payload("obs_st", obs=[ST_ROW]))
            drain = Drain(spool, db)
            assert await drain.once() == 2, drain.last_error_code
            assert await counts(db) == (2, 0)
            assert drain.counts["unprojected"] == 2
            async with db.begin() as c:
                await seed(c, HUB, DEVICES)
            since = datetime(2023, 11, 14, tzinfo=UTC)
            assert (await reproject(db, since, page=1))[:2] == (2, 2)
            assert await counts(db) == (2, 1)
            assert await scalar(db, "SELECT count(*) FROM weather.obs_st") == 1
            # Idempotent: a second pass finds every row already present.
            assert (await reproject(db, since))[:2] == (2, 0)
            assert (await reproject(db, datetime(2030, 1, 1, tzinfo=UTC)))[:2] == (0, 0)
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


async def strike_rows(db: AsyncEngine) -> list[dict[str, Any]]:
    async with db.connect() as c:
        return [
            dict(row)
            for row in (
                await c.execute(text("SELECT * FROM weather.evt_strike ORDER BY row_idx"))
            ).mappings()
        ]


def test_same_second_strikes_keep_distinct_values_and_public_events(tmp_path: Path) -> None:
    from weather.api.cursors import CursorCodec
    from weather.api.models import EventQuery
    from weather.api.service import WeatherService
    from weather.api.source import WeatherReader
    from weather.events.job import reconcile

    async def check() -> None:
        db, worker, api = engine("weather_ingest"), engine("weather_worker"), engine("weather_api")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            # Live arrival order is deliberately the reverse of reproject's UUID order.
            first = append(
                spool, payload("evt_strike", evt=[1700000000, 10, 100]), receipt_id=uuid.UUID(int=2)
            )
            second = append(
                spool, payload("evt_strike", evt=[1700000000, 20, 200]), receipt_id=uuid.UUID(int=1)
            )
            drain = seeded(spool, db)
            assert await drain.once() == 2, drain.last_error_code
            assert await counts(db, "evt_strike") == (2, 2)
            original = await strike_rows(db)
            assert [row["row_idx"] for row in original] == [0, 1]
            assert [row["receipt_id"] for row in original] == [first.id, second.id]
            assert [row["values"] for row in original] == [
                {"distance": 10, "energy": 100},
                {"distance": 20, "energy": 200},
            ]

            append(spool, first.raw)  # A new receipt ID for an identical datagram.
            # JSONB numeric equality, not raw bytes or receipt-dependent future quality.
            numeric = first.raw.replace(b"1700000000, 10, 100", b"1.7e9, 10.0, 1e2")
            assert numeric != first.raw
            duplicate = Receipt.create(numeric, spool.incarnation, RECEIVED_NS - 300_000_000_000)
            assert spool.append(duplicate)
            assert await drain.once() == 2, drain.last_error_code
            assert await counts(db, "evt_strike") == (4, 2)
            assert drain.counts["projected"] == 2
            assert await strike_rows(db) == original
            since = datetime(2023, 11, 14, tzinfo=UTC)
            for _ in range(2):
                assert (await reproject(db, since, page=1))[:2] == (4, 0)
                assert await strike_rows(db) == original

            end = datetime.fromtimestamp(1700000000, UTC) + timedelta(minutes=5)
            async with worker.begin() as c:
                assert (await reconcile(c, end=end, authority="event"))["created"] == 2
            service = WeatherService(WeatherReader(api), CursorCodec(b"k" * 64), clock=lambda: end)
            public = await service.events(EventQuery())
            assert len(public.items) == 2
            assert {item.kind for item in public.items} == {"lightning_strike"}
            assert {item.distance_km for item in public.items} == {10, 20}
            assert all(item.strikes == 1 for item in public.items)
            assert len({item.id for item in public.items}) == 2
            async with worker.begin() as c:
                again = await reconcile(c, end=end, authority="event")
                assert again["created"] == again["revised"] == again["withdrawn"] == 0
            assert (await service.events(EventQuery())).items == public.items
        finally:
            spool.close()
            for item in (db, worker, api):
                await item.dispose()

    asyncio.run(check())


def test_reproject_preserves_legacy_strike_zero_and_recovers_same_second(tmp_path: Path) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            first = Receipt.create(
                payload("evt_strike", evt=[1700000000, 10, 100]),
                spool.incarnation,
                RECEIVED_NS,
                receipt_id=uuid.UUID(int=3),
            )
            lost = Receipt.create(
                payload("evt_strike", evt=[1700000000, 10, 200]),
                spool.incarnation,
                RECEIVED_NS,
                receipt_id=uuid.UUID(int=1),
            )
            duplicate = Receipt.create(
                first.raw, spool.incarnation, RECEIVED_NS, receipt_id=uuid.UUID(int=2)
            )
            async with db.begin() as c:
                await seed(c, HUB, DEVICES)
                for receipt in (first, lost, duplicate):
                    assert await drain_module.store(c, receipt, "parsed", None)
                # A pre-fix projection kept only ordinal zero; the other raw receipts survived.
                await c.execute(
                    text("""
                    INSERT INTO weather.evt_strike
                      (device_id,receipt_id,message_type,source_ts,row_idx,"values",quality)
                    SELECT id,:receipt,'evt_strike',to_timestamp(1700000000),0,
                           CAST(:values AS jsonb),CAST(:quality AS jsonb)
                    FROM weather.device WHERE private_id='SYNTHETIC-ST'
                    """),
                    {
                        "receipt": first.id,
                        "values": json.dumps({"distance": 10, "energy": 100}),
                        "quality": json.dumps({"valid": True, "reason": "valid", "invalid": []}),
                    },
                )
            (legacy,) = await strike_rows(db)
            since = datetime(2023, 11, 14, tzinfo=UTC)
            assert (await reproject(db, since, page=1))[:2] == (3, 1)
            recovered = await strike_rows(db)
            assert recovered[0] == legacy  # Including its primary key, provenance and quality.
            assert recovered[1]["row_idx"] == 1
            assert recovered[1]["receipt_id"] == lost.id
            assert recovered[1]["values"] == {"distance": 10, "energy": 200}
            assert await counts(db, "evt_strike") == (3, 2)
            assert (await reproject(db, since, page=1))[:2] == (3, 0)
            assert await strike_rows(db) == recovered
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_non_strike_families_keep_packet_ordinal_identity(tmp_path: Path) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            # Equal values at equal times remain two observations at different packet ordinals.
            append(spool, payload("obs_st", obs=[ST_ROW, ST_ROW]))
            append(spool, payload())
            drain = seeded(spool, db)
            assert await drain.once() == 2, drain.last_error_code
            # Changed values at an existing ordinal still keep the first row for these families.
            changed = list(ST_ROW)
            changed[7] = 25
            append(spool, payload("obs_st", obs=[changed]))
            append(spool, payload(ob=[1700000000, 9, 90]))
            assert await drain.once() == 2, drain.last_error_code
            assert await counts(db, "obs_st") == (4, 2)
            assert await counts(db) == (4, 1)
            assert drain.counts["projected"] == 3
            async with db.connect() as c:
                observations = (
                    await c.execute(
                        text('SELECT row_idx,"values" FROM weather.obs_st ORDER BY row_idx')
                    )
                ).all()
                assert [row.row_idx for row in observations] == [0, 1]
                assert all(row.values["air_temperature"] == 20 for row in observations)
            wind = await scalar(db, "SELECT \"values\"->>'wind_speed' FROM weather.rapid_wind")
            assert wind == "2.3"
            assert (await reproject(db, datetime(2023, 11, 14, tzinfo=UTC)))[:2] == (4, 0)
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


@pytest.mark.parametrize("same_values", [True, False], ids=["duplicate", "distinct"])
def test_live_strike_and_reproject_retry_an_ordinal_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_values: bool
) -> None:
    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            archived = Receipt.create(
                payload("evt_strike", evt=[1700000000, 10, 100]), spool.incarnation, RECEIVED_NS
            )
            async with db.begin() as c:
                await seed(c, HUB, DEVICES)
                assert await drain_module.store(c, archived, "parsed", None)
            live = append(
                spool, payload("evt_strike", evt=[1700000000, 10, 100 if same_values else 200])
            )
            drain = Drain(spool, db)
            barrier = asyncio.Barrier(2)
            selected: list[tuple[int, bool]] = []
            connections: set[AsyncConnection] = set()
            attempts: list[tuple[int, uuid.UUID, bool]] = []
            original_execute = AsyncConnection.execute

            async def synchronized_execute(
                connection: AsyncConnection, statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                sql = str(statement)
                result = await original_execute(connection, statement, *args, **kwargs)
                if "AS next_idx" in sql and "FROM weather.evt_strike" in sql:
                    frozen = result.freeze()
                    row = frozen().one()
                    selected.append((row.next_idx, row.seen))
                    if connection not in connections:
                        connections.add(connection)
                        # Both SELECTs have finished against an empty canonical group before
                        # either INSERT runs. One INSERT must lose, regardless of scheduling.
                        await barrier.wait()
                    return frozen()
                if "INSERT INTO weather.evt_strike" in sql:
                    frozen = result.freeze()
                    parameters = args[0]
                    attempts.append(
                        (parameters["idx"], parameters["receipt"], frozen().first() is not None)
                    )
                    return frozen()
                return result

            since = datetime(2023, 11, 14, tzinfo=UTC)
            with monkeypatch.context() as patch:
                patch.setattr(AsyncConnection, "execute", synchronized_execute)
                async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
                    draining = tasks.create_task(drain.once())
                    replaying = tasks.create_task(reproject(db, since))
            assert draining.result() == 1, drain.last_error_code
            receipts, projected, replay_counts = replaying.result()
            expected = 1 if same_values else 2
            assert receipts == 1
            assert drain.counts["projected"] + projected == expected
            assert drain.counts["drain_errors"] == drain.counts["drain_quarantined"] == 0
            assert replay_counts["reproject_errors"] == 0
            assert len(connections) == 2
            assert selected[:2] == [(0, False), (0, False)]
            assert selected[2:] == [(1, same_values)]
            assert sum(not inserted for _, _, inserted in attempts) == 1
            assert {receipt for idx, receipt, _ in attempts if idx == 0} == {archived.id, live.id}
            assert sorted(idx for idx, _, _ in attempts) == ([0, 0] if same_values else [0, 0, 1])
            assert await counts(db, "evt_strike") == (2, expected)
            rows = await strike_rows(db)
            assert [row["row_idx"] for row in rows] == list(range(expected))
            assert {row["values"]["energy"] for row in rows} == (
                {100} if same_values else {100, 200}
            )
            assert (await reproject(db, since, page=1))[:2] == (2, 0)
            assert await strike_rows(db) == rows
            assert spool.stats()["depth"] == 0
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_opposite_strike_group_order_recovers_after_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DBAPIError

    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            raw_x = payload("evt_strike", evt=[1700000000, 10, 100])
            raw_y = payload("evt_strike", evt=[1700000001, 20, 200])
            # Reproject reads Y then X by receipt UUID; the live batch drains X then Y.
            async with db.begin() as c:
                await seed(c, HUB, DEVICES)
                for ordinal, raw in enumerate((raw_y, raw_x), 1):
                    receipt = Receipt.create(
                        raw, spool.incarnation, RECEIVED_NS, receipt_id=uuid.UUID(int=ordinal)
                    )
                    assert await drain_module.store(c, receipt, "parsed", None)
            append(spool, raw_x)
            append(spool, raw_y)
            drain = Drain(spool, db)
            barrier = asyncio.Barrier(2)
            first_inserts: dict[AsyncConnection, datetime] = {}
            deadlocks: list[DBAPIError] = []
            original_execute = AsyncConnection.execute

            async def synchronized_execute(
                connection: AsyncConnection, statement: Any, *args: Any, **kwargs: Any
            ) -> Any:
                strike_insert = "INSERT INTO weather.evt_strike" in str(statement)
                try:
                    result = await original_execute(connection, statement, *args, **kwargs)
                except DBAPIError as error:
                    if drain_module.sqlstate(error) == "40P01":
                        deadlocks.append(error)
                    raise
                if strike_insert and connection not in first_inserts:
                    first_inserts[connection] = args[0]["source"]
                    # Hold both successful first inserts uncommitted. The second inserts
                    # each need the other transaction's ordinal, forcing a real PG deadlock.
                    await barrier.wait()
                return result

            since = datetime(2023, 11, 14, tzinfo=UTC)
            with monkeypatch.context() as patch:
                patch.setattr(AsyncConnection, "execute", synchronized_execute)
                async with asyncio.timeout(20):
                    drained, replayed = await asyncio.gather(
                        drain.once(), reproject(db, since), return_exceptions=True
                    )
            assert len(first_inserts) == 2
            assert set(first_inserts.values()) == {
                datetime.fromtimestamp(1700000000, UTC),
                datetime.fromtimestamp(1700000001, UTC),
            }
            assert len(deadlocks) == 1
            if drained == 0:
                # Drain rolls back the batch and retains both receipts for its normal retry.
                assert drain.last_error_code == "40P01"
                assert drain.counts["drain_errors"] == 1
                assert drain.counts["committed"] == drain.counts["projected"] == 0
                assert spool.stats()["depth"] == 2
                assert not isinstance(replayed, BaseException)
                assert replayed[:2] == (2, 2)
                assert await drain.once() == 2, drain.last_error_code
                assert drain.counts["projected"] == 0
            else:
                # Reproject deliberately propagates a systemic error; an explicit rerun is safe.
                assert drained == 2, drain.last_error_code
                assert isinstance(replayed, DBAPIError)
                assert drain_module.sqlstate(replayed) == "40P01"
                assert drain.counts["drain_errors"] == 0
                assert drain.counts["projected"] == 2
            assert drain.counts["drain_quarantined"] == 0
            assert spool.stats()["depth"] == 0
            assert await counts(db, "evt_strike") == (4, 2)
            async with db.connect() as c:
                rows = (
                    await c.execute(text("SELECT * FROM weather.evt_strike ORDER BY source_ts"))
                ).all()
            assert len({row.id for row in rows}) == 2
            assert [row.row_idx for row in rows] == [0, 0]
            assert [row.values for row in rows] == [
                {"distance": 10, "energy": 100},
                {"distance": 20, "energy": 200},
            ]
            for _ in range(2):
                replay = await reproject(db, since)
                assert replay[:2] == (4, 0)
                assert replay[2]["reproject_errors"] == 0
                async with db.connect() as c:
                    assert (
                        await c.execute(text("SELECT * FROM weather.evt_strike ORDER BY source_ts"))
                    ).all() == rows
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


@pytest.mark.parametrize("point", ["after_spool_commit", "after_db_commit"])
def test_abrupt_kill_replays_exactly_once(tmp_path: Path, point: str) -> None:
    # Guard and fixture preparation happened before subprocess creation. Never run on the Mac.
    source = """
import asyncio,os
from pathlib import Path
from test_ingest_integration import DEVICES,HUB,engine,payload
from collections import Counter
from weather.telemetry.drain import Drain,seed
from weather.telemetry.spool import Spool,Receipt
async def run():
    spool=Spool(Path(os.environ["SYNTHETIC_SPOOL"]),1<<20)
    receipt=Receipt.create(payload(),spool.incarnation,1700000001000000000)
    assert spool.append(receipt)
    if os.environ["SYNTHETIC_KILL_POINT"]=="after_db_commit":
        db=engine("weather_ingest")
        async with db.begin() as c:
            await seed(c,HUB,DEVICES)
            await Drain(spool,db)._receipt(c,receipt,Counter())
    os._exit(17)
asyncio.run(run())
"""
    env = {
        **os.environ,
        "SYNTHETIC_SPOOL": str(tmp_path / "spool"),
        "SYNTHETIC_KILL_POINT": point,
        "PYTHONPATH": os.pathsep.join([str(Path("app").resolve()), str(Path(__file__).parent)]),
    }
    child = subprocess.run([sys.executable, "-c", source], env=env, capture_output=True, timeout=40)
    assert child.returncode == 17, "Abrupt-process fixture did not reach its bounded kill point"

    async def check() -> None:
        db = engine("weather_ingest")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            stable = spool.batch()[0].receipt
            drain = seeded(spool, db)
            await drain.once()
            assert drain.counts["drain_errors"] == 0, drain.last_error_code
            assert await counts(db) == (1, 1)
            async with db.connect() as c:
                row = (
                    await c.execute(text("SELECT id,raw_bytes FROM weather.telemetry_receipt"))
                ).one()
                assert row.id == stable.id and row.raw_bytes == stable.raw
            assert spool.stats()["depth"] == 0
        finally:
            spool.close()
            await db.dispose()

    asyncio.run(check())


def test_database_outage_then_recovery_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = drain_module.project

    async def check() -> None:
        admin, db, doomed = engine(), engine("weather_ingest"), engine("weather_ingest")
        await guard(db)
        url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"]).set(username="weather_ingest")
        unavailable = create_async_engine(
            url.update_query_dict({"host": str(tmp_path / "unavailable-socket")}),
            echo=False,
            connect_args={"timeout": 1},
        )
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            receiver = Receiver(AdmissionConfig(7, HUB, DEVICES), spool)
            # Already seeded, so every attempt reaches spool.batch() and the batch transaction.
            down = Drain(spool, unavailable)
            for n in range(3):
                r = receiver.accept(
                    Datagram(
                        payload(ob=[1700000000 + n * 3, 2.3, 128]),
                        7,
                        "192.0.2.1",
                        50222,
                        RECEIVED_NS + n * 3_000_000_000,
                    )
                )
                assert r is not None
                # Receiving continues during the outage; nothing is acknowledged.
                assert await down.once() == 0
                assert spool.stats()["depth"] == n + 1
            assert down.counts["drain_errors"] == 3 and down.counts["spool_ack_errors"] == 0

            async def terminated(db: Any, receipt_id: uuid.UUID, packet: Any, counts: Any) -> int:
                # Every receipt is written inside the batch; the connection dies before COMMIT.
                rows = await original(db, receipt_id, packet, counts)
                if packet.rows[0].source_ts == 1700000006:
                    pid = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                    async with admin.connect() as c:
                        stmt = text("SELECT pg_terminate_backend(:pid,5000)")
                        assert (await c.execute(stmt, {"pid": pid})).scalar_one()
                return rows

            monkeypatch.setattr(drain_module, "project", terminated)
            # Unseeded, so project() also counts unprojected rows that must never be reported.
            lost = Drain(spool, doomed)
            assert await lost.once() == 0
            monkeypatch.setattr(drain_module, "project", original)
            assert lost.counts["drain_errors"] == 1 and lost.counts["spool_ack_errors"] == 0
            assert lost.counts["committed"] == lost.counts["unprojected"] == 0
            assert spool.stats()["depth"] == 3
            assert await counts(db) == (0, 0)
            up = seeded(spool, db)
            assert await up.once() == 3, up.last_error_code
            assert spool.stats()["depth"] == 0
            assert up.counts["committed"] == up.counts["projected"] == 3
            assert await counts(db) == (3, 3)
            assert await source_epochs(db) == [1700000000, 1700000003, 1700000006]
            assert await up.once() == 0 and await counts(db) == (3, 3)
        finally:
            spool.close()
            for item in (unavailable, doomed, db, admin):
                await item.dispose()

    asyncio.run(check())


def test_uncommitted_sqlite_tail_is_not_an_invented_receipt(tmp_path: Path) -> None:
    source = """
import os
from pathlib import Path
from weather.telemetry.spool import Spool,Receipt
spool=Spool(Path(os.environ["SYNTHETIC_SPOOL"]),1<<20)
for raw in [b"synthetic-committed-1",b"synthetic-committed-2"]:
    assert spool.append(Receipt.create(raw,spool.incarnation,1700000001000000000))
db=spool._conn_required()
db.execute("BEGIN IMMEDIATE")
db.execute("INSERT INTO receipt(receipt_id,incarnation,received_ns,sha256,raw,charge) "
           "SELECT receipt_id,incarnation,received_ns,sha256,raw,charge FROM receipt LIMIT 1")
os._exit(17)
"""
    env = {
        **os.environ,
        "SYNTHETIC_SPOOL": str(tmp_path / "spool"),
        "PYTHONPATH": str(Path("app").resolve()),
    }
    child = subprocess.run([sys.executable, "-c", source], env=env, capture_output=True, timeout=10)
    assert child.returncode == 17
    spool = Spool(tmp_path / "spool", 1 << 20)
    try:
        assert [item.receipt.raw for item in spool.batch()] == [
            b"synthetic-committed-1",
            b"synthetic-committed-2",
        ]
        assert not (tmp_path / "spool" / "quarantine").exists()
    finally:
        spool.close()


def test_public_observations_gate_on_validity_and_private_tables_denied(tmp_path: Path) -> None:
    from sqlalchemy.exc import DBAPIError

    async def check() -> None:
        ingest = engine("weather_ingest")
        api = engine("weather_api")
        spool = Spool(tmp_path / "spool", 1 << 20)
        try:
            invalid = list(ST_ROW)
            invalid[0], invalid[8], invalid[12] = 1700000060, 101, 1
            future = [1700009999, *ST_ROW[1:]]
            append(spool, payload("obs_st", obs=[ST_ROW, invalid, future]))
            drain = seeded(spool, ingest)
            assert await drain.once() == 1, drain.last_error_code
            async with api.begin() as c:
                rows = (
                    (
                        await c.execute(
                            text("SELECT * FROM public_api.observations ORDER BY observed_at")
                        )
                    )
                    .mappings()
                    .all()
                )
                public = json.dumps([dict(r) for r in rows], default=str)
                assert "SYNTHETIC" not in public and "192.0.2.1" not in public
                assert "battery" not in rows[0]["values"]
                assert rows[0]["values"]["air_temperature"] == 20
                assert rows[0]["quality"] == {"valid": True, "reason": "valid", "invalid": []}
                assert rows[1]["values"]["relative_humidity"] is None
                assert rows[1]["values"]["precip_accumulated"] == 1
                assert rows[1]["quality"]["invalid"] == ["relative_humidity"]
                assert rows[2]["quality"] == {
                    "valid": False,
                    "reason": "future_timestamp",
                    "invalid": [],
                }
                assert all(value is None for value in rows[2]["values"].values())
                forged = (
                    await c.execute(
                        text("""
                    SELECT public_api.public_metric_values(CAST(:v AS jsonb),CAST(:q AS jsonb)),
                           public_api.public_metric_quality(CAST(:r AS jsonb))
                """),
                        {
                            "v": json.dumps({"air_temperature": 1}),
                            "q": json.dumps({"valid": "true", "invalid": "air_temperature"}),
                            "r": json.dumps({"reason": "SYNTHETIC-SECRET"}),
                        },
                    )
                ).one()
                assert forged[0] == {"air_temperature": None}
                assert forged[1] == {"valid": False, "reason": "unknown", "invalid": []}
                for table in ("telemetry_receipt", "device", "obs_st"):
                    with pytest.raises(DBAPIError) as error:
                        async with c.begin_nested():
                            await c.execute(text("SELECT * FROM weather." + table))
                    assert getattr(error.value.orig, "sqlstate", None) == "42501"
        finally:
            spool.close()
            await ingest.dispose()
            await api.dispose()

    asyncio.run(check())
