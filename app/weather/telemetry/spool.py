# SPDX-License-Identifier: MIT
"""One SQLite WAL/FULL commit per datagram; canonical receipt IDs survive replay."""

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .parse import MAX_DATAGRAM_BYTES

# Never add untrusted SQLite values. Mirror Receipt.charge for datagrams,
# retaining the original integer reservation for a type-damaged payload.
_CHARGE = (
    "CASE WHEN typeof(raw)!='blob' AND typeof(charge)='integer' "
    f"AND charge BETWEEN 1 AND {MAX_DATAGRAM_BYTES + 256} THEN charge "
    "ELSE coalesce(length(CAST(raw AS BLOB)),0)+256 END"
)


def _decode_text(data: bytes) -> str | bytes:
    # Return malformed TEXT to the same row-level checks as unexpected BLOBs.
    try:
        return data.decode()
    except UnicodeDecodeError:
        return data


class SpoolError(RuntimeError):
    pass


@dataclass(frozen=True)
class Receipt:
    id: uuid.UUID
    receiver_incarnation: str
    received_ns: int
    raw: bytes = field(repr=False)
    sha256: str
    quarantine_reason: str | None = None

    @classmethod
    def create(
        cls,
        raw: bytes,
        incarnation: str,
        received_ns: int,
        *,
        receipt_id: uuid.UUID | None = None,
        quarantine_reason: str | None = None,
    ) -> Receipt:
        if len(raw) > MAX_DATAGRAM_BYTES or received_ns < 0:
            raise SpoolError("Invalid datagram receipt metadata")
        return cls(
            receipt_id or uuid.uuid4(),
            incarnation,
            received_ns,
            raw,
            hashlib.sha256(raw).hexdigest(),
            quarantine_reason,
        )

    @property
    def charge(self) -> int:
        return len(self.raw) + 256


@dataclass(frozen=True)
class PendingReceipt:
    sequence: int
    receipt: Receipt = field(repr=False)


class Spool:
    """The owner lock is local SQLite custody, not a network/CNI writer-fencing system."""

    def __init__(
        self,
        root: Path,
        capacity_bytes: int = 1 << 30,
        data_capacity_bytes: int | None = None,
    ) -> None:
        if not root.is_absolute() or capacity_bytes < 131072:
            raise SpoolError("Invalid spool capacity or path")
        self.root, self.capacity_bytes = root, capacity_bytes
        self.reserve_bytes = min(8 << 20, capacity_bytes // 8)
        self.data_capacity_bytes = (
            capacity_bytes - self.reserve_bytes
            if data_capacity_bytes is None
            else data_capacity_bytes
        )
        if not 0 < self.data_capacity_bytes <= capacity_bytes - self.reserve_bytes:
            raise SpoolError("Invalid spool data allowance")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._owner = (root / "owner.lock").open("a+b")
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._owner.close()
            raise SpoolError("Spool already has an active owner") from None
        self._mutex = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.incarnation = str(uuid.uuid4())
        self.checkpoint_errors = 0
        # Process-lifetime counters; quarantined rows each lose exactly one receipt.
        self.quarantined_rows = 0
        self.unreadable_generations = 0
        self._depth = self._pending_bytes = 0
        try:
            self._open()
            self._fsync_dir(self.root / "active")
            self._fsync_dir(self.root)
        except BaseException:
            if self._conn is not None:
                self._conn.close()
            self._owner.close()
            raise

    def _conn_required(self) -> sqlite3.Connection:
        if self._conn is None:
            raise SpoolError("Spool is closed")
        return self._conn

    def _open(self) -> None:
        active = self.root / "active"
        existed = False
        corrupt = False
        try:
            try:
                (active / "records.sqlite").stat()
                existed = True
            except FileNotFoundError:
                pass
            active.mkdir(mode=0o700, exist_ok=True)
            for attempt in range(2):
                self._conn = sqlite3.connect(
                    active / "records.sqlite",
                    isolation_level=None,
                    check_same_thread=False,
                    timeout=1,
                )
                db = self._conn
                if not existed:
                    break
                result = db.execute("PRAGMA quick_check").fetchall()
                if result == [("ok",)]:
                    break
                # SQLite can return read failures as diagnostic rows, not exceptions.
                # Even a repeated I/O diagnostic is not evidence of corruption.
                for (message,) in result:
                    for code in re.findall(r"error code[= ]+(\d+)", message):
                        if int(code) & 0xFF not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                            raise sqlite3.DatabaseError("Spool integrity read unavailable")
                if attempt:
                    corrupt = True
                    raise sqlite3.DatabaseError("Spool integrity check failed")
                db.close()
                self._conn = None
                # Verify storage reads with bounded memory, then confirm on a fresh
                # connection so a one-time check failure cannot strand receipts.
                for name in ("records.sqlite", "records.sqlite-wal"):
                    try:
                        stream = (active / name).open("rb")
                    except FileNotFoundError:
                        if name.endswith("-wal"):
                            continue
                        raise
                    with stream:
                        while stream.read(1 << 20):
                            pass
            if db.execute("PRAGMA page_count").fetchone()[0] == 0:
                db.execute("PRAGMA auto_vacuum=FULL")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
                raise sqlite3.DatabaseError("WAL unavailable")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA wal_autocheckpoint=1")
            db.execute("PRAGMA journal_size_limit=65536")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(
                f"PRAGMA max_page_count={(self.capacity_bytes - self.reserve_bytes) // page_size}"
            )
            db.execute("""
                CREATE TABLE IF NOT EXISTS receipt(
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,receipt_id TEXT NOT NULL,
                    incarnation TEXT NOT NULL,received_ns INTEGER NOT NULL,
                    quarantine_reason TEXT,sha256 TEXT NOT NULL,raw BLOB NOT NULL,
                    charge INTEGER NOT NULL CHECK(charge>0))
            """)
            db.text_factory = _decode_text
            self._depth, self._pending_bytes = db.execute(
                f"SELECT count(*),coalesce(sum({_CHARGE}),0) FROM receipt"
            ).fetchone()
        except (sqlite3.DatabaseError, OSError) as exc:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.DatabaseError):
                    self._conn.close()
            self._conn = None
            # Extended SQLite codes retain the primary result in their low byte.
            # Storage/locking failures and unavailable WAL do not prove corruption.
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if not existed or (
                not corrupt and code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
            ):
                raise SpoolError("Spool storage unavailable") from None
            # Proven corruption: keep the whole generation for offline recovery.
            self._quarantine_active()
            self._open()

    def _quarantine_active(self) -> None:
        destination = self.root / "quarantine"
        destination.mkdir(mode=0o700, exist_ok=True)
        os.rename(self.root / "active", destination / str(uuid.uuid4()))
        self._fsync_dir(destination)
        self._fsync_dir(self.root)
        self.unreadable_generations += 1

    def _quarantine_row(self, sequence: int, raw: Any, raw_type: str, rid: str | bytes) -> None:
        # TEXT arrives as a BLOB cast so invalid UTF-8 and embedded NUL survive.
        # Numeric encodings round-trip without decimal floating-point rounding.
        if raw_type == "blob":
            content = raw
            suffix = "bin"
        else:
            value = (
                raw.hex()
                if raw_type in ("text", "real")
                else str(raw)
                if raw_type == "integer"
                else None
            )
            content = json.dumps(
                {"version": 1, "sqlite_type": raw_type, "value": value}, sort_keys=True
            ).encode("ascii")
            suffix = "sqlite-value.json"
        destination = self.root / "quarantine"
        destination.mkdir(mode=0o700, exist_ok=True)
        if raw_type == "blob":
            identity = rid.encode() if isinstance(rid, str) else rid
            self._save_copy(destination, sequence, "receipt-id", identity)
        self._save_copy(destination, sequence, suffix, content)
        self._fsync_dir(destination)
        self._fsync_dir(self.root)
        with self._transaction():
            charge = (
                self._conn_required()
                .execute(f"DELETE FROM receipt WHERE sequence=? RETURNING {_CHARGE}", (sequence,))
                .fetchone()
            )
        if charge:
            self._depth -= 1
            self._pending_bytes -= charge[0]
            self.quarantined_rows += 1

    def _save_copy(self, destination: Path, sequence: int, suffix: str, content: bytes) -> None:
        path = destination / f"row-{self.incarnation}-{sequence}.{suffix}"
        attempt = 0
        while True:
            try:
                stream = path.open("xb")
            except FileExistsError:
                # A failed delete (or fsync) can leave the complete copy behind.
                # Never accept a partial/different copy, or overwrite its evidence.
                with path.open("rb") as existing:
                    if existing.read(len(content) + 1) == content:
                        os.fsync(existing.fileno())
                        break
                attempt += 1
                path = destination / f"row-{self.incarnation}-{sequence}-{attempt}.{suffix}"
                continue
            with stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            break

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _transaction(self) -> Any:
        db = self._conn_required()
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
            db.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.DatabaseError):
                db.execute("ROLLBACK")
            raise

    def _checkpoint(self) -> None:
        try:
            result = self._conn_required().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.DatabaseError:
            result = (1,)
        if result[0]:
            self.checkpoint_errors += 1

    def physical_bytes(self) -> int:
        """Active generation only; quarantined files do not count against capacity."""
        try:
            return sum(
                path.stat().st_size for path in (self.root / "active").iterdir() if path.is_file()
            )
        except OSError:
            raise SpoolError("Spool capacity accounting unavailable") from None

    def append(self, receipt: Receipt) -> bool:
        with self._mutex:
            if hashlib.sha256(receipt.raw).hexdigest() != receipt.sha256:
                raise SpoolError("Receipt checksum differs")
            try:
                # Leave bounded transaction headroom; no old row is ever overwritten.
                reservation = 2 * receipt.charge + 65536
                if (
                    self._pending_bytes + receipt.charge > self.data_capacity_bytes
                    or self.physical_bytes() + reservation
                    > self.capacity_bytes - self.reserve_bytes
                ):
                    return False
                with self._transaction():
                    self._conn_required().execute(
                        """
                        INSERT INTO receipt(
                            receipt_id,incarnation,received_ns,quarantine_reason,sha256,raw,charge)
                        VALUES(?,?,?,?,?,?,?)
                    """,
                        (
                            str(receipt.id),
                            receipt.receiver_incarnation,
                            receipt.received_ns,
                            receipt.quarantine_reason,
                            receipt.sha256,
                            receipt.raw,
                            receipt.charge,
                        ),
                    )
                self._depth += 1
                self._pending_bytes += receipt.charge
                self._checkpoint()
                return True
            except sqlite3.DatabaseError, OSError:
                raise SpoolError("Spool commit unavailable; receipt outcome is uncertain") from None

    def batch(self, max_rows: int = 128, max_bytes: int = 1 << 20) -> list[PendingReceipt]:
        """Drain-only read. A row that cannot be decoded is moved aside alone."""
        with self._mutex:
            rows = (
                self._conn_required()
                .execute(
                    "SELECT sequence,receipt_id,incarnation,received_ns,quarantine_reason,"
                    "sha256,CASE WHEN typeof(raw)='text' THEN CAST(raw AS BLOB) ELSE raw END,"
                    f"charge,typeof(raw),{_CHARGE} FROM receipt ORDER BY sequence LIMIT ?",
                    (max_rows,),
                )
                .fetchall()
            )
            result: list[PendingReceipt] = []
            charged = 0
            for seq, rid, incarnation, received, reason, sha, raw, stored, raw_type, charge in rows:
                if result and charged + charge > max_bytes:
                    break
                try:
                    if raw_type != "blob" or hashlib.sha256(raw).hexdigest() != sha:
                        raise ValueError("Stored checksum differs")
                    if (
                        not isinstance(rid, str)
                        or not isinstance(incarnation, str)
                        or "\0" in incarnation
                        or type(received) is not int
                        or not (reason is None or isinstance(reason, str) and "\0" not in reason)
                    ):
                        raise TypeError("Stored metadata differs")
                    value = Receipt(uuid.UUID(rid), incarnation, received, raw, sha, reason)
                except ValueError, TypeError, AttributeError:
                    self._quarantine_row(seq, raw, raw_type, rid)
                    continue
                if rid != str(value.id) or type(stored) is not int or stored != charge:
                    # Restore canonical spelling before handing off to the drain. Keep
                    # the same UUID and the exact acknowledgement predicate on replay.
                    with self._transaction():
                        updated = self._conn_required().execute(
                            "UPDATE receipt SET receipt_id=?,charge=? "
                            "WHERE sequence=? AND receipt_id=? AND sha256=?",
                            (str(value.id), charge, seq, rid, sha),
                        )
                        if updated.rowcount != 1:
                            raise SpoolError("Receipt changed during metadata repair")
                    logging.getLogger(__name__).warning("spool_metadata_repaired")
                result.append(PendingReceipt(seq, value))
                charged += charge
            return result

    def acknowledge(self, rows: list[PendingReceipt]) -> None:
        """Caller may invoke this only after the CNPG transaction commit returned successfully."""
        with self._mutex:
            removed = charged = 0
            with self._transaction():
                for row in rows:
                    stored = (
                        self._conn_required()
                        .execute(
                            "DELETE FROM receipt WHERE sequence=? AND receipt_id=? AND sha256=? "
                            f"RETURNING {_CHARGE}",
                            (row.sequence, str(row.receipt.id), row.receipt.sha256),
                        )
                        .fetchone()
                    )
                    if stored:
                        removed += 1
                        charged += stored[0]
                    elif self._conn_required().execute(
                        "SELECT 1 FROM receipt WHERE sequence=?", (row.sequence,)
                    ).fetchone():
                        # Already gone is an idempotent retry; still present is no progress.
                        raise SpoolError("Receipt changed before acknowledgement")
            self._depth -= removed
            self._pending_bytes -= charged
            self._checkpoint()

    def oldest_received_ns(self) -> int | None:
        with self._mutex:
            value = self._conn_required().execute(
                "SELECT min(received_ns) FROM receipt WHERE typeof(received_ns)='integer'"
            ).fetchone()
            return value[0] if value else None

    def stats(self) -> dict[str, Any]:
        with self._mutex:
            physical = self.physical_bytes()
            fraction = max(
                self._pending_bytes / self.data_capacity_bytes,
                physical / (self.capacity_bytes - self.reserve_bytes),
            )
            return {
                "depth": self._depth,
                "pending_bytes": self._pending_bytes,
                "physical_bytes": physical,
                "capacity_bytes": self.capacity_bytes,
                "data_capacity_bytes": self.data_capacity_bytes,
                "pressure": "critical"
                if fraction >= 0.85
                else "warning"
                if fraction >= 0.70
                else "normal",
                "quarantined_rows": self.quarantined_rows,
                "unreadable_generations": self.unreadable_generations,
                "checkpoint_errors": self.checkpoint_errors,
            }

    def close(self) -> None:
        with self._mutex:
            if self._conn is not None:
                self._checkpoint()
                self._conn.close()
                self._conn = None
            fcntl.flock(self._owner, fcntl.LOCK_UN)
            self._owner.close()
