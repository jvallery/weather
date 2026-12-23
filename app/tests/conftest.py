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
    queue = session.config.getoption("--queue", None)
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
        key = (data, width, height)
        if key not in DECODED and (frame := ffmpeg.decode_jpeg(data, width, height)):
            DECODED[key] = frame
        return DECODED.get(key)

    monkeypatch.setattr(render, "decode_jpeg", decode)
