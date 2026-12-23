# SPDX-License-Identifier: MIT
"""Bounded first-connect retry, CA renewal and migration timeouts; no database is started here."""

import asyncio
import contextlib
import ssl
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import event
from weather.db import connection
from weather.db.connection import DatabaseUnavailable, wait_for_database

ROOT = Path(__file__).resolve().parents[2]


class Engine:
    """Refuses `failures` connects (or hangs) before accepting one."""

    def __init__(self, failures: int, *, hang: bool = False) -> None:
        self.failures, self.hang, self.attempts = failures, hang, 0

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Any]:
        self.attempts += 1
        if self.attempts <= self.failures:
            if self.hang:
                await asyncio.sleep(3600)
            raise ConnectionRefusedError("refused")

        class Connection:
            async def execute(self, statement: Any) -> None:
                return None

        yield Connection()


def test_first_connect_retries_until_the_database_accepts() -> None:
    engine = Engine(3)
    asyncio.run(wait_for_database(engine, timeout=10))  # type: ignore[arg-type]
    assert engine.attempts == 4


def test_first_connect_fails_within_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "ATTEMPT_SECONDS", 0.2)
    for engine in (Engine(10**6), Engine(10**6, hang=True)):
        started = time.monotonic()
        with pytest.raises(DatabaseUnavailable):
            asyncio.run(wait_for_database(engine, timeout=0.6))  # type: ignore[arg-type]
        # A hung attempt is cut off too, so the whole wait stays near its budget.
        assert time.monotonic() - started < 1.5


def certificates(directory: Path) -> None:
    """One CA key with an expired and a renewed certificate, as CNPG renews it, and a server."""
    (directory / "openssl.cnf").write_text(
        "[req]\ndistinguished_name=name\n[name]\n"
        "[ca]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n"
        "subjectKeyIdentifier=hash\n"
        "[server]\nbasicConstraints=critical,CA:FALSE\nsubjectAltName=IP:127.0.0.1\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
    )

    def openssl(*arguments: str) -> None:
        subprocess.run(["openssl", *arguments], cwd=directory, check=True, capture_output=True)

    for name in ("ca", "server"):
        openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", f"{name}.key")
    issue = ("req", "-x509", "-config", "openssl.cnf", "-extensions")
    authority = (*issue, "ca", "-key", "ca.key", "-subj", "/CN=authority")
    openssl(*authority, "-not_before", "20260101000000Z", "-not_after", "20260401000000Z",
            "-out", "expired.crt")  # fmt: skip
    openssl(*authority, "-days", "1", "-out", "renewed.crt")
    openssl(*issue, "server", "-key", "server.key", "-subj", "/CN=server", "-days", "1",
            "-CA", "renewed.crt", "-CAkey", "ca.key", "-out", "server.crt")  # fmt: skip


def test_new_connections_read_the_renewed_ca(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WEATHER_CI_DATABASE_URL", raising=False)
    certificates(tmp_path)
    mounted = tmp_path / "mounted"
    mounted.mkdir()
    (mounted / "username").write_text("weather_api")
    (mounted / "password").write_text("unused")
    (mounted / "ca.crt").symlink_to(tmp_path / "expired.crt")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")

    async def refuse_login(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """PostgreSQL up to the login: SSLRequest, TLS handshake, startup message, FATAL."""
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            await reader.readexactly(8)
            writer.write(b"S")
            await writer.start_tls(tls)
            await reader.readexactly(int.from_bytes(await reader.readexactly(4)) - 4)
            error = b"SFATAL\0VFATAL\0C28000\0Mlogin refused\0\0"
            writer.write(b"E" + (len(error) + 4).to_bytes(4) + error)
            await writer.drain()
        writer.close()

    async def scenario() -> None:
        server = await asyncio.start_server(refuse_login, "127.0.0.1")
        port = server.sockets[0].getsockname()[1]
        engine = connection.create_database_engine(directory=mounted)

        @event.listens_for(engine.sync_engine, "do_connect")
        def use_test_server(_dialect: Any, _record: Any, _args: Any, parameters: Any) -> None:
            parameters.update(host="127.0.0.1", port=port)

        async with server:
            with pytest.raises(ssl.SSLCertVerificationError, match="certificate has expired"):
                await engine.connect()
            # kubelet replaces a mounted file the same way: a new symlink, renamed over the old one.
            (mounted / "next").symlink_to(tmp_path / "renewed.crt")
            (mounted / "next").replace(mounted / "ca.crt")
            with pytest.raises(asyncpg.InvalidAuthorizationSpecificationError, match="refused"):
                await engine.connect()
        await engine.dispose()

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_migration_sets_lock_and_statement_timeouts_in_its_transaction() -> None:
    sql = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    begin = sql.index("BEGIN;")
    assert begin < sql.index("SET LOCAL lock_timeout = '10s'") < sql.index("CREATE TABLE")
    assert begin < sql.index("SET LOCAL statement_timeout = '60s'") < sql.index("CREATE TABLE")
    assert sql.count("COMMIT;") == 1
