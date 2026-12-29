# SPDX-License-Identifier: MIT
"""Bounded first-connect retry, CA renewal and migration timeouts; no database is started here."""

import asyncio
import contextlib
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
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


@pytest.mark.parametrize("host", [None, "recovered-pg-rw", "recovered-pg-ro"])
def test_database_host_preserves_verify_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str | None
) -> None:
    monkeypatch.delenv("WEATHER_CI_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_HOST", raising=False)
    if host is not None:
        monkeypatch.setenv("DATABASE_HOST", host)
    certificates(tmp_path)
    (tmp_path / "username").write_text("weather_api")
    (tmp_path / "password").write_text("unused")
    (tmp_path / "ca.crt").symlink_to(tmp_path / "renewed.crt")
    engine = connection.create_database_engine(directory=tmp_path)
    assert engine.url.host == (host or "weather-pg-rw")
    # Inspect the actual parameters passed to asyncpg, including the renewal hook.
    args, parameters = engine.sync_engine.dialect.create_connect_args(engine.url)
    engine.sync_engine.dialect.dispatch.do_connect(
        engine.sync_engine.dialect, None, args, parameters
    )
    assert parameters["ssl"].verify_mode == ssl.CERT_REQUIRED
    assert parameters["ssl"].check_hostname is True
    asyncio.run(engine.dispose())


def test_standby_default_and_service_name_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_HOST", raising=False)
    assert connection.database_host("weather-pg-ro") == "weather-pg-ro"
    for host in ("a-rw", "a" * 60 + "-rw", "recovered-pg-ro"):
        monkeypatch.setenv("DATABASE_HOST", host)
        assert connection.database_host("weather-pg-ro") == host


@pytest.mark.parametrize(
    "host",
    [
        "",
        " ",
        " weather-pg-rw",
        "weather-pg-rw\n",
        "postgresql://weather-pg-rw",
        "weather-pg-rw:5432",
        "/var/run/postgresql",
        "127.0.0.1",
        "::1",
        "*.weather",
        "weather-pg-rw.example.org",
        "weather-pg-rw.weather.svc.cluster.local",
        "WEATHER-pg-rw",
        "weather_pg-rw",
        "-weather-rw",
        "weather--rw",
        "weather-pg",
        "a" * 61 + "-rw",
    ],
)
def test_invalid_database_host_fails_before_reading_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("DATABASE_HOST", host)
    with pytest.raises(connection.DatabaseConfigurationError, match="Invalid DATABASE_HOST"):
        connection.create_database_engine(directory=tmp_path / "missing")


@pytest.mark.parametrize(
    "username,password",
    [
        ("postgres", "unused"),
        ("weather_api", ""),
        ("weather_api", "changeme"),
        ("weather_api", "placeholder"),
        ("weather_api", "password"),
    ],
)
def test_recovered_host_keeps_role_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, username: str, password: str
) -> None:
    monkeypatch.delenv("WEATHER_CI_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_HOST", "recovered-pg-rw")
    monkeypatch.setattr(connection, "database_tls", lambda _: ssl.create_default_context())
    (tmp_path / "username").write_text(username)
    (tmp_path / "password").write_text(password)
    with pytest.raises(connection.DatabaseConfigurationError, match="Invalid database"):
        connection.create_database_engine(directory=tmp_path)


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


def test_only_an_answer_limit_changes_how_connections_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("WEATHER_CI_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_HOST", raising=False)
    monkeypatch.setattr(connection, "database_tls", lambda _: ssl.create_default_context())
    (tmp_path / "username").write_text("weather_worker")
    (tmp_path / "password").write_text("unused")
    plain = connection.create_database_engine(directory=tmp_path).sync_engine
    limited = connection.create_database_engine(directory=tmp_path, command_timeout=7).sync_engine
    for engine, seconds in ((plain, None), (limited, 7)):
        parameters: dict[str, Any] = {}

        @event.listens_for(engine, "do_connect")
        def seen(_d: Any, _r: Any, _a: Any, found: Any, into: Any = parameters) -> None:
            into.update(found)
            raise ConnectionRefusedError

        with pytest.raises(ConnectionRefusedError):
            engine.connect()
        assert parameters["command_timeout"] == seconds
        settings = parameters["server_settings"]
        assert ("tcp_keepalives_idle" in settings) is (seconds is not None)

    # A keepalive that finds nobody ends the wait although no answer limit has passed yet.
    with socket.socket() as opened:
        transport = SimpleNamespace(get_extra_info=lambda _: opened)
        wrapped = SimpleNamespace(driver_connection=SimpleNamespace(_transport=transport))
        assert event.contains(limited, "connect", connection._detect_dead_peer)
        assert not event.contains(plain, "connect", connection._detect_dead_peer)
        connection._detect_dead_peer(wrapped, None)
        for option, (level, value) in connection.DEAD_PEER_OPTIONS.items():
            assert opened.getsockopt(level, option) == value
