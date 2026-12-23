# SPDX-License-Identifier: MIT
"""Shared between the test files: `--queue`, and a decoder that does not repeat itself."""

import functools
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


@pytest.fixture
def decode_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decode each distinct JPEG of a test once. Every decode is an FFmpeg process, and a test that
    renders the same captures again, or few captures into many blocks, repeats most of them."""
    from weather.pipeline import render

    monkeypatch.setattr(render, "decode_jpeg", functools.cache(render.decode_jpeg))
