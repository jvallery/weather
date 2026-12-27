# SPDX-License-Identifier: MIT
"""An early encoder exit reaches the pipeline retry log as a fixed cause."""

import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from weather.logs import JsonFormatter
from weather.pipeline import ffmpeg
from weather.pipeline.worker import Worker


@pytest.mark.parametrize(
    ("message", "cause"),
    [("No space left on device", "disk_full"), ("unknown", "broken_pipe")],
)
def test_encoder_pipe_failure_is_diagnosed_in_retry_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, message: str, cause: str
) -> None:
    # The write exceeds pipe capacity. Close the read end before reporting the error.
    script = (
        "import os; os.close(0); "
        f"os.write(2, b'/example/output: {message}' + b'x'*100000); "
        "raise SystemExit(1)"
    )
    monkeypatch.setattr(ffmpeg, "_base", lambda: [sys.executable, "-c", script])
    with pytest.raises(ffmpeg.FFmpegError) as caught:
        ffmpeg.encode_renditions(Path("unused"), 1, [], raw=(2048, 2048), feed=[bytes(2048**2 * 3)])

    worker = SimpleNamespace(config=SimpleNamespace(camera="skycam_east"), backoff={})
    Worker._failed(worker, SimpleNamespace(id=uuid4()), datetime.now(UTC), "encode", caught.value)
    line = JsonFormatter("pipeline").format(caplog.records[-1])
    entry = json.loads(line)
    assert entry["event"] == "segment_retry"
    assert (entry["detail"], entry["cause"], entry["frame"]) == ("renditions", cause, 0)
    assert "/example" not in line and len(line) < 1024


def test_feed_exception_keeps_its_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ffmpeg, "_base", lambda: [sys.executable, "-c", "pass"])
    error = BrokenPipeError()

    def feed() -> Iterator[bytes]:
        yield b"abc"
        raise error

    with pytest.raises(BrokenPipeError) as caught:
        ffmpeg.encode_renditions(Path("unused"), 2, [], raw=(1, 1), feed=feed())
    assert caught.value is error
