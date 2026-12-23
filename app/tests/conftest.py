# SPDX-License-Identifier: MIT
"""Shared between the test files: `--queue`, and a decoder that does not repeat itself."""

import hashlib
from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--queue",
        type=Path,
        metavar="DIR",
        help="share the tests with the other pytest processes that name the same directory",
    )


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        text = "mark.integration"
        if item.get_closest_marker("integration") and text not in item.path.read_text():
            raise pytest.UsageError(
                f"{item.nodeid}: scripts/ci_integration.sh takes the files that contain {text!r}"
            )


def pytest_runtestloop(session: pytest.Session) -> bool | None:
    """With --queue, run the next test that no other process has taken until none is left, so the
    processes end together however long each test takes, and together they run every test once."""
    queue = session.config.getoption("--queue")
    if queue is None or session.testsfailed or session.config.option.collectonly:
        return None  # pytest's own loop, which also reports what could not be collected
    for item in session.items:
        try:
            (queue / hashlib.sha256(item.nodeid.encode()).hexdigest()).touch(exist_ok=False)
        except FileExistsError:
            continue
        # Which test follows is not known yet, so every fixture ends here.
        item.config.hook.pytest_runtest_protocol(item=item, nextitem=None)
        if session.shouldfail:
            raise session.Failed(session.shouldfail)
        if session.shouldstop:
            raise session.Interrupted(session.shouldstop)
    return True


DECODED: dict[tuple[bytes, int, int], bytes] = {}


@pytest.fixture
def decode_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The renderer tests render the same few hundred captures again and again, and each decode is
    an FFmpeg process: most of the work of these tests. This process decodes each good capture once;
    one that FFmpeg refuses goes to FFmpeg every time."""
    from weather.pipeline import ffmpeg, render

    def decode(data: bytes, width: int, height: int) -> bytes | None:
        COUNT[0] += 1
        key = (data, width, height)
        if key not in DECODED and (frame := ffmpeg.decode_jpeg(data, width, height)):
            DECODED[key] = frame
        return DECODED.get(key)

    monkeypatch.setattr(render, "decode_jpeg", decode)


COUNT = [0]


# TEMPORARY MEASURING BELOW
# ruff: noqa: E501


def pytest_configure(config: pytest.Config) -> None:
    import sys
    import time

    from weather.pipeline import ffmpeg

    spent: dict[str, list[float]] = {}
    config.stash[SPENT] = spent
    real = ffmpeg.subprocess

    class Module:
        def __getattr__(self, name: str) -> object:
            return getattr(real, name)

        def run(self, *args: object, **kwargs: object) -> object:
            started = time.monotonic()
            try:
                return real.run(*args, **kwargs)
            finally:
                row = spent.setdefault(sys._getframe(1).f_code.co_name, [0, 0])
                row[0] += 1
                row[1] += time.monotonic() - started

        def Popen(self, *args: object, **kwargs: object) -> object:
            row = spent.setdefault("popen " + sys._getframe(1).f_code.co_qualname, [0, 0])
            row[0] += 1
            return real.Popen(*args, **kwargs)

    ffmpeg.subprocess = Module()


SPENT = pytest.StashKey[dict[str, list[float]]]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> object:
    import resource
    import time

    spent = item.config.stash[SPENT]
    spent.clear()
    COUNT[0] = 0
    started = time.monotonic()
    own, children = (
        resource.getrusage(resource.RUSAGE_SELF),
        resource.getrusage(resource.RUSAGE_CHILDREN),
    )
    try:
        return (yield)
    finally:
        own2, children2 = (
            resource.getrusage(resource.RUSAGE_SELF),
            resource.getrusage(resource.RUSAGE_CHILDREN),
        )
        cpu = own2.ru_utime + own2.ru_stime - own.ru_utime - own.ru_stime
        sub = children2.ru_utime + children2.ru_stime - children.ru_utime - children.ru_stime
        took = time.monotonic() - started
        if took > 0.8:
            parts = "; ".join(f"{k} {n:.0f}x {t:.1f}s" for k, (n, t) in spent.items())
            print(
                f"\nSPENT {took:5.1f} s cpu {cpu:5.1f} + {sub:5.1f} {item.name[:90]} | asked {COUNT[0]} {parts}"
            )
