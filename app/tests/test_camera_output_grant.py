# SPDX-License-Identifier: MIT
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from weather.pipeline.output_grant import CameraOutputGrant


def test_grant_is_pinned_at_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WEATHER_CAMERA_OUTPUT_OWNER", raising=False)
    monkeypatch.delenv("WEATHER_CAMERA_OUTPUT_EPOCH", raising=False)
    original = CameraOutputGrant.from_environment("skycam_east")
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_OWNER", "recovery")
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_EPOCH", "12")
    assert original == CameraOutputGrant("skycam_east", "ordinary", 0)
    assert CameraOutputGrant.from_environment("skycam_east") == CameraOutputGrant(
        "skycam_east", "recovery", 12
    )


@pytest.mark.parametrize(
    ("owner", "epoch"),
    [
        (None, "1"),
        ("ordinary", None),
        ("unknown", "1"),
        ("recovery", "0"),
        ("ordinary", "-1"),
        ("ordinary", str(2**63)),
        ("ordinary", "01"),
    ],
)
def test_partial_or_invalid_grant_fails_closed(
    monkeypatch: pytest.MonkeyPatch, owner: str | None, epoch: str | None
) -> None:
    for name, value in (("OWNER", owner), ("EPOCH", epoch)):
        key = f"WEATHER_CAMERA_OUTPUT_{name}"
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="owner and epoch"):
        CameraOutputGrant.from_environment("skycam_east")


def test_helper_starts_only_preview_and_archive_with_a_matching_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from weather.pipeline import worker

    config = worker.PipelineConfig.from_environment("skycam_east", {})
    db = MagicMock()
    db.dispose = AsyncMock()
    connection = db.begin.return_value.__aenter__.return_value
    store = MagicMock()
    store.aclose = AsyncMock()
    preview = MagicMock()
    preview.run = AsyncMock()
    hours = AsyncMock()
    for name in ("Cleanup", "Worker", "Housekeeping"):
        monkeypatch.setattr(worker, name, MagicMock(side_effect=AssertionError(name)))
    monkeypatch.setattr(worker, "create_database_engine", lambda **_: db)
    monkeypatch.setattr(worker, "wait_for_database", AsyncMock())
    monkeypatch.setattr(worker.ObjectStore, "from_environment", lambda _: store)
    monkeypatch.setattr(worker, "PreviewProducer", lambda *args, **kwargs: preview)
    monkeypatch.setattr(worker, "_archive_hours", hours)
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_OWNER", "recovery")
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_EPOCH", "1")
    with pytest.raises(ValueError, match="selected pipeline mode"):
        asyncio.run(worker.main_async(config))
    asyncio.run(worker.main_async(config, outputs_only=True))
    connection.execute.assert_awaited_once()
    assert connection.execute.await_args.args[1] == {
        "camera": "skycam_east",
        "owner": "recovery",
        "epoch": 1,
    }
    preview.run.assert_awaited_once()
    hours.assert_awaited_once()
    assert hours.await_args.args[0].camera == "skycam_east"
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_OWNER", "ordinary")
    monkeypatch.setenv("WEATHER_CAMERA_OUTPUT_EPOCH", "2")
    with pytest.raises(ValueError, match="selected pipeline mode"):
        asyncio.run(worker.main_async(config, outputs_only=True))


def test_recovery_checks_capture_settings_independently_of_render_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from weather.pipeline import worker

    monkeypatch.setattr(worker, "load_regions", MagicMock(side_effect=AssertionError("renderer")))
    env = {
        "WEATHER_PIPELINE_GEOMETRY": "640x360",
        "WEATHER_PIPELINE_SHUTTER_DEGREES": "bad",
        "WEATHER_PIPELINE_BLOCK_FRAMES": "bad",
        "WEATHER_KEOGRAM_REGIONS": "/missing/render-regions",
    }
    config = worker.PipelineConfig.from_environment("skycam_east", env, outputs_only=True)
    assert (config.expected.width, config.expected.height) == (640, 360)
    with pytest.raises(ValueError, match="Invalid pipeline configuration"):
        worker.PipelineConfig.from_environment("skycam_east", env)
    with pytest.raises(ValueError, match="Invalid pipeline configuration"):
        worker.PipelineConfig.from_environment(
            "skycam_east", {**env, "WEATHER_PREVIEW_SKEW_SECONDS": "29"}, outputs_only=True
        )
