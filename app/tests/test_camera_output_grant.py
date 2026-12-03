# SPDX-License-Identifier: MIT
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
