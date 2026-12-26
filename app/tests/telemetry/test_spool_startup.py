# SPDX-License-Identifier: MIT
"""Startup storage faults must not strand pending receipts in quarantine."""

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from weather.telemetry.spool import Receipt, Spool, SpoolError


def sqlite_error(code: int | None) -> sqlite3.DatabaseError:
    error = sqlite3.DatabaseError("synthetic startup failure")
    if code is not None:
        error.sqlite_errorcode = code
    return error


def inject_once(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    failure: BaseException | list[tuple[str]],
    *,
    times: int = 1,
) -> list[sqlite3.Connection]:
    connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []
    fired = 0

    class Connection(sqlite3.Connection):
        def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal fired
            if sql == stage and fired < times:
                fired += 1
                if isinstance(failure, BaseException):
                    raise failure
                return Mock(fetchall=lambda: failure, fetchone=lambda: failure[0])
            return super().execute(sql, *args, **kwargs)

    def open_db(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal fired
        if stage == "connect" and fired < times:
            fired += 1
            assert isinstance(failure, BaseException)
            raise failure
        db = connect(*args, **kwargs, factory=Connection)
        connections.append(db)
        return db

    monkeypatch.setattr(sqlite3, "connect", open_db)
    return connections


@pytest.mark.parametrize("stage", ["connect", "PRAGMA quick_check", "PRAGMA journal_mode=WAL"])
@pytest.mark.parametrize(
    "code",
    [
        None,
        sqlite3.SQLITE_IOERR_READ,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    ],
)
def test_storage_error_preserves_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, code: int | None
) -> None:
    assert_pending_survives(tmp_path, monkeypatch, stage, sqlite_error(code))


@pytest.mark.parametrize("stage", ["connect", "PRAGMA quick_check", "PRAGMA journal_mode=WAL"])
def test_os_error_preserves_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    assert_pending_survives(tmp_path, monkeypatch, stage, OSError("synthetic I/O failure"))


def test_wal_unavailable_preserves_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert_pending_survives(tmp_path, monkeypatch, "PRAGMA journal_mode=WAL", [("delete",)])


def assert_pending_survives(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    failure: BaseException | list[tuple[str]],
) -> None:
    spool = Spool(root)
    receipts = [
        Receipt.create(raw, spool.incarnation, n)
        for n, raw in enumerate([b"synthetic-first", b"\x00synthetic-second\xff"])
    ]
    try:
        for receipt in receipts:
            assert spool.append(receipt)
    finally:
        spool.close()
    active = root / "active"
    inode = active.stat().st_ino
    original = {p.name: (p.stat().st_ino, p.read_bytes()) for p in active.iterdir()}
    connections = inject_once(monkeypatch, stage, failure)
    with pytest.raises(SpoolError, match="Spool storage unavailable"):
        Spool(root)
    assert active.stat().st_ino == inode
    assert not (root / "quarantine").exists()
    for name, (file_inode, contents) in original.items():
        assert (active / name).stat().st_ino == file_inode
        assert (active / name).read_bytes() == contents
    for db in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("SELECT 1")
    # Reopening also proves the failed start released the owner lock.
    reopened = Spool(root)
    try:
        rows = reopened.batch()
        assert [row.receipt for row in rows] == receipts
        assert reopened.stats()["unreadable_generations"] == 0
        reopened.acknowledge(rows)
        assert reopened.stats()["depth"] == 0
    finally:
        reopened.close()


@pytest.mark.parametrize("stage", ["connect", "PRAGMA auto_vacuum=FULL", "PRAGMA synchronous=FULL"])
def test_incomplete_first_start_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    inject_once(monkeypatch, stage, sqlite_error(sqlite3.SQLITE_IOERR))
    with pytest.raises(SpoolError):
        Spool(tmp_path)
    inode = (tmp_path / "active").stat().st_ino
    reopened = Spool(tmp_path)
    try:
        assert (tmp_path / "active").stat().st_ino == inode
        assert not (tmp_path / "quarantine").exists()
        assert reopened._conn_required().execute("PRAGMA auto_vacuum").fetchone() == (1,)
        receipt = Receipt.create(b"synthetic retry", reopened.incarnation, 1)
        assert reopened.append(receipt)
        assert reopened.batch()[0].receipt == receipt
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "failure",
    [
        [("synthetic integrity failure",)],
        sqlite_error(sqlite3.SQLITE_CORRUPT),
        sqlite_error(sqlite3.SQLITE_CORRUPT_INDEX),
        sqlite_error(sqlite3.SQLITE_NOTADB),
    ],
)
def test_proven_corruption_quarantines_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException | list[tuple[str]],
) -> None:
    spool = Spool(tmp_path)
    receipt = Receipt.create(b"synthetic pending", spool.incarnation, 1)
    assert spool.append(receipt)
    spool.close()
    original = (tmp_path / "active" / "records.sqlite").read_bytes()
    inject_once(monkeypatch, "PRAGMA quick_check", failure, times=2)
    recovered = Spool(tmp_path)
    try:
        kept = list((tmp_path / "quarantine").glob("*/records.sqlite"))
        assert len(kept) == 1 and kept[0].read_bytes() == original
        assert recovered.stats()["unreadable_generations"] == 1
        assert recovered.stats()["depth"] == 0
    finally:
        recovered.close()


@pytest.mark.parametrize("code", [sqlite3.SQLITE_IOERR_READ, sqlite3.SQLITE_IOERR_CORRUPTFS])
@pytest.mark.parametrize("times", [1, 100])
def test_integrity_read_diagnostic_preserves_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, times: int
) -> None:
    spool = Spool(tmp_path)
    receipt = Receipt.create(b"synthetic pending", spool.incarnation, 1)
    assert spool.append(receipt)
    spool.close()
    with monkeypatch.context() as patch:
        inject_once(
            patch,
            "PRAGMA quick_check",
            [(f"*** in database main ***\nPage 2: unable to get the page. error code={code}",)],
            times=times,
        )
        with pytest.raises(SpoolError):
            Spool(tmp_path)
        assert not (tmp_path / "quarantine").exists()
    reopened = Spool(tmp_path)
    try:
        assert reopened.batch()[0].receipt == receipt
    finally:
        reopened.close()


@pytest.mark.parametrize("read_fails", [False, True])
def test_integrity_failure_needs_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_fails: bool
) -> None:
    spool = Spool(tmp_path)
    receipt = Receipt.create(b"synthetic pending", spool.incarnation, 1)
    assert spool.append(receipt)
    spool.close()
    with monkeypatch.context() as patch:
        inject_once(patch, "PRAGMA quick_check", [("synthetic unconfirmed failure",)])
        if read_fails:
            real_open = Path.open

            def open_file(path: Path, *args: Any, **kwargs: Any) -> Any:
                if path.name == "records.sqlite":
                    raise OSError("synthetic read failure")
                return real_open(path, *args, **kwargs)

            patch.setattr(Path, "open", open_file)
            with pytest.raises(SpoolError):
                Spool(tmp_path)
        else:
            reopened = Spool(tmp_path)
            assert reopened.batch()[0].receipt == receipt
            reopened.close()
        assert not (tmp_path / "quarantine").exists()
    reopened = Spool(tmp_path)
    try:
        assert reopened.batch()[0].receipt == receipt
    finally:
        reopened.close()


def test_persistent_corruption_cannot_quarantine_new_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Spool(tmp_path).close()
    inject_once(monkeypatch, "connect", sqlite_error(sqlite3.SQLITE_CORRUPT), times=100)
    with pytest.raises(SpoolError):
        Spool(tmp_path)
    assert len(list((tmp_path / "quarantine").iterdir())) == 1


def test_stat_failure_preserves_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spool = Spool(tmp_path)
    receipt = Receipt.create(b"synthetic pending", spool.incarnation, 1)
    assert spool.append(receipt)
    spool.close()
    real_stat = Path.stat

    def stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.name == "records.sqlite":
            raise OSError("synthetic stat failure")
        return real_stat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        with pytest.raises(SpoolError):
            Spool(tmp_path)
        assert not (tmp_path / "quarantine").exists()
    reopened = Spool(tmp_path)
    try:
        assert reopened.batch()[0].receipt == receipt
    finally:
        reopened.close()
