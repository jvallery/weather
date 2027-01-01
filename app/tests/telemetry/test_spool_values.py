# SPDX-License-Identifier: MIT
"""Lossless quarantine custody for SQLite's non-BLOB storage classes."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from weather.telemetry.spool import Receipt, Spool, SpoolError

VALUES = [
    pytest.param("text", b"synthetic\x00text", id="text"),
    pytest.param("text", b"synthetic\xff\xfe", id="invalid-utf8"),
    pytest.param("integer", -(1 << 63), id="integer-min"),
    pytest.param("integer", (1 << 63) - 1, id="integer-max"),
    pytest.param("real", 0.1, id="real"),
    pytest.param("real", -0.0, id="negative-zero"),
    pytest.param("real", float("inf"), id="infinity"),
    pytest.param("null", None, id="null"),
]


def corrupt_spool(root: Path, kind: str, value: Any) -> tuple[Spool, Receipt]:
    # A synthetic nullable schema permits the otherwise impossible NULL fixture.
    (root / "active").mkdir(parents=True)
    db = sqlite3.connect(root / "active" / "records.sqlite")
    db.execute("""CREATE TABLE receipt(
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,receipt_id TEXT NOT NULL,
        incarnation TEXT NOT NULL,received_ns INTEGER NOT NULL,quarantine_reason TEXT,
        sha256 TEXT NOT NULL,raw BLOB,charge INTEGER NOT NULL CHECK(charge>0))""")
    db.close()
    spool = Spool(root, 1 << 20)
    # For TEXT the bytes still match the checksum: the storage class must reject it.
    bad = Receipt.create(value if kind == "text" else b"synthetic-bad", spool.incarnation, 1)
    good = Receipt.create(b"synthetic-good", spool.incarnation, 2)
    assert spool.append(bad) and spool.append(good)
    expression = "CAST(? AS TEXT)" if kind == "text" else "?"
    spool._conn_required().execute(
        f"UPDATE receipt SET raw={expression} WHERE sequence=1", (value,)
    )
    return spool, good


def recover(path: Path, kind: str, value: Any) -> None:
    evidence = json.loads(path.read_bytes())
    assert evidence["version"] == 1 and evidence["sqlite_type"] == kind
    encoded = evidence["value"]
    if kind == "text":
        assert bytes.fromhex(encoded) == value
    elif kind == "integer":
        assert int(encoded) == value
    elif kind == "real":
        assert float.fromhex(encoded).hex() == value.hex()
    else:
        assert encoded is None


@pytest.mark.parametrize(("kind", "value"), VALUES)
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "failure",
    ["none", "write", "flush", "file_sync", "directory_sync", "root_sync", "delete", "commit"],
)
def test_typed_quarantine_survives_fault_retry_and_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    value: Any,
    restart: bool,
    failure: str,
) -> None:
    root = tmp_path / "spool"
    spool, good = corrupt_spool(root, kind, value)
    try:
        db = spool._conn_required()
        original = db.execute("SELECT typeof(raw),CAST(raw AS BLOB) FROM receipt").fetchall()
        before = spool.stats()
        destination = root / "quarantine"
        path = destination / f"row-{spool.incarnation}-1.sqlite-value.json"
        events: list[str] = []
        open_path, fsync, sync_dir = Path.open, os.fsync, spool._fsync_dir

        class NewFile:
            def __init__(self, p: Path) -> None:
                self.stream = open_path(p, "xb")

            def __enter__(self) -> Any:
                return self

            def __exit__(self, *args: Any) -> Any:
                return self.stream.__exit__(*args)

            def write(self, content: bytes) -> int:
                events.append("write")
                if failure == "write":
                    self.stream.write(b"partial")
                    raise OSError("synthetic partial write")
                return self.stream.write(content)

            def flush(self) -> None:
                events.append("flush")
                if failure == "flush":
                    raise OSError("synthetic flush failure")
                self.stream.flush()

            def fileno(self) -> int:
                return self.stream.fileno()

        def open_file(p: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if mode == "xb":
                return NewFile(p)
            return open_path(p, mode, *args, **kwargs)

        def sync_file(fd: int) -> None:
            events.append("file_sync")
            # Evidence must already be outside Python's userspace buffer at fsync.
            recover(path, kind, value)
            if failure == "file_sync":
                raise OSError("synthetic file sync failure")
            fsync(fd)

        def sync_directory(p: Path) -> None:
            event = "root_sync" if p == root else "directory_sync"
            events.append(event)
            if failure == event:
                raise OSError("synthetic directory sync failure")
            sync_dir(p)

        def authorize(action: int, operation: str | None, *args: object) -> int:
            if action == sqlite3.SQLITE_DELETE:
                # The original value and its directory entries must be durable first.
                assert events == [
                    "write", "flush", "file_sync", "directory_sync", "file_sync",
                    "root_sync", "file_sync",
                ]
                recover(path, kind, value)
                if failure == "delete":
                    return sqlite3.SQLITE_DENY
            if (
                action == sqlite3.SQLITE_TRANSACTION
                and operation == "COMMIT"
                and failure == "commit"
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", open_file)
            patch.setattr(os, "fsync", sync_file)
            patch.setattr(spool, "_fsync_dir", sync_directory)
            db.set_authorizer(authorize)
            if failure == "none":
                assert [item.receipt for item in spool.batch()] == [good]
            else:
                with pytest.raises((OSError, sqlite3.DatabaseError)):
                    spool.batch()
                assert db.execute(
                    "SELECT typeof(raw),CAST(raw AS BLOB) FROM receipt"
                ).fetchall() == original
                assert spool.stats()["depth"] == before["depth"]
                assert spool.stats()["pending_bytes"] == before["pending_bytes"]
                assert spool.stats()["quarantined_rows"] == 0
            db.set_authorizer(None)

        copies = {p: p.read_bytes() for p in destination.iterdir()}
        if restart:
            spool.close()
            spool = Spool(root, 1 << 20)
        batch = spool.batch()
        assert [item.receipt for item in batch] == [good]
        assert spool.stats()["depth"] == 1
        assert spool.stats()["pending_bytes"] == good.charge
        assert spool.stats()["quarantined_rows"] == (0 if restart and failure == "none" else 1)
        for p, content in copies.items():
            assert p.read_bytes() == content
        complete = [p for p in destination.iterdir() if p.read_bytes() != b"partial"]
        assert complete
        for p in complete:
            recover(p, kind, value)
        spool.acknowledge(batch)
        assert spool.batch() == [] and spool.stats()["depth"] == 0
        spool.close()
        spool = Spool(root, 1 << 20)
        assert spool.batch() == []
        for p in complete:
            recover(p, kind, value)
    finally:
        spool.close()


@pytest.mark.parametrize(("kind", "value"), VALUES)
def test_typed_quarantine_preserves_collisions_and_reuses_identical_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, value: Any,
) -> None:
    spool, good = corrupt_spool(tmp_path / "spool", kind, value)
    try:
        destination = spool.root / "quarantine"
        destination.mkdir()
        path = destination / f"row-{spool.incarnation}-1.sqlite-value.json"
        path.write_bytes(b"different evidence")
        legacy = path.with_name(f"row-{spool.incarnation}-1.bin")
        legacy.write_bytes(b"legacy evidence")
        db = spool._conn_required()
        db.set_authorizer(
            lambda action, *args: sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_DELETE else sqlite3.SQLITE_OK
        )
        with pytest.raises(sqlite3.DatabaseError):
            spool.batch()
        sibling = destination / f"row-{spool.incarnation}-1-1.sqlite-value.json"
        recover(sibling, kind, value)
        copies = {p: p.read_bytes() for p in destination.iterdir()}
        events: list[str] = []
        fsync, sync_dir = os.fsync, spool._fsync_dir

        def fail_sync(fd: int) -> None:
            raise OSError("synthetic reused-file sync failure")

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail_sync)
            with pytest.raises(OSError):
                spool.batch()
        assert spool.stats()["depth"] == 2 and spool.stats()["quarantined_rows"] == 0

        def sync_file(fd: int) -> None:
            events.append("fsync")
            fsync(fd)

        def sync_directory(p: Path) -> None:
            events.append("root" if p == spool.root else "quarantine")
            sync_dir(p)

        def authorize(action: int, *args: object) -> int:
            if action == sqlite3.SQLITE_DELETE:
                assert events == ["fsync", "quarantine", "fsync", "root", "fsync"]
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", sync_file)
            patch.setattr(spool, "_fsync_dir", sync_directory)
            assert [item.receipt for item in spool.batch()] == [good]
        db.set_authorizer(None)
        assert {p: p.read_bytes() for p in destination.iterdir()} == copies
        assert path.read_bytes() == b"different evidence"
        assert legacy.read_bytes() == b"legacy evidence"
        assert spool.stats()["quarantined_rows"] == 1
    finally:
        spool.close()


@pytest.mark.parametrize("damage", ["charge", "receipt_id"])
def test_damaged_charge_leaves_later_receipts_drainable(
    tmp_path: Path, damage: str, caplog: pytest.LogCaptureFixture,
) -> None:
    spool = Spool(tmp_path)
    try:
        items = [Receipt.create(bytes(n), spool.incarnation, n) for n in range(1, 5)]
        assert all(spool.append(item) for item in items)
        db = spool._conn_required()
        change = (
            "charge='broken'" if damage == "charge"
            else "receipt_id='{' || upper(receipt_id) || '}'"
        )
        db.execute(f"UPDATE receipt SET {change} WHERE sequence IN (1,3)")
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        spool.close()
        spool = Spool(tmp_path)
        pending = sum(item.charge for item in items)
        assert spool.stats()["pending_bytes"] == pending
        assert len(spool.batch(max_bytes=items[0].charge)) == 1
        batch = spool.batch()
        assert [p.receipt for p in batch] == items

        # Simulate a failed local commit after the downstream transaction succeeded.
        def deny_commit(action: int, operation: str | None, *args: object) -> int:
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db = spool._conn_required()
        db.set_authorizer(deny_commit)
        with pytest.raises(sqlite3.DatabaseError):
            spool.acknowledge(batch)
        db.set_authorizer(None)
        assert spool.batch() == batch
        assert spool.stats()["pending_bytes"] == pending
        spool.close()
        spool = Spool(tmp_path)
        assert spool.batch() == batch
        # A newly damaged charge must not break an otherwise exact acknowledgement.
        if damage == "charge":
            spool._conn_required().execute("UPDATE receipt SET charge='broken' WHERE sequence=1")
        else:
            # A mismatch at acknowledgement must roll back the entire local delete.
            spool._conn_required().execute(
                "UPDATE receipt SET receipt_id='{' || receipt_id || '}' WHERE sequence=2"
            )
            with pytest.raises(SpoolError):
                spool.acknowledge(batch)
            assert spool.batch() == batch
        spool.acknowledge(batch[:2])
        assert spool.batch() == batch[2:]
        assert caplog.messages.count("spool_metadata_repaired") == (2 if damage == "charge" else 3)
        assert spool.stats()["pending_bytes"] == sum(item.charge for item in items[2:])
        spool.acknowledge(batch[2:])
        assert spool.batch() == []
        assert spool.stats()["depth"] == spool.stats()["pending_bytes"] == 0
    finally:
        spool.close()


@pytest.mark.parametrize("column", [
    "receipt_id", "incarnation", "received_ns", "quarantine_reason", "sha256",
])
def test_undecodable_metadata_is_quarantined_alone(tmp_path: Path, column: str) -> None:
    spool = Spool(tmp_path)
    try:
        items = [Receipt.create(bytes(n), spool.incarnation, n) for n in range(1, 5)]
        assert all(spool.append(item) for item in items)
        db = spool._conn_required()
        db.execute(
            f"UPDATE receipt SET {column}=CAST(x'FF' AS TEXT),charge='broken' "
            "WHERE sequence IN (1,3)"
        )
        spool.close()
        spool = Spool(tmp_path)
        batch = spool.batch()
        assert [p.receipt for p in batch] == items[1::2]
        assert spool.stats()["quarantined_rows"] == 2
        assert spool.stats()["pending_bytes"] == sum(item.charge for item in items[1::2])
        for seq in (1, 3):
            path = tmp_path / "quarantine" / f"row-{spool.incarnation}-{seq}.bin"
            item = items[seq - 1]
            assert path.read_bytes() == item.raw
            expected = b"\xff" if column == "receipt_id" else str(item.id).encode()
            assert path.with_suffix(".receipt-id").read_bytes() == expected
        spool.close()
        spool = Spool(tmp_path)
        assert spool.batch() == batch
        spool.acknowledge(batch)
        assert spool.batch() == []
        assert spool.stats()["depth"] == spool.stats()["pending_bytes"] == 0
    finally:
        spool.close()
