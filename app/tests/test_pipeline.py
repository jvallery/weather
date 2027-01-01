# SPDX-License-Identifier: MIT
"""Renderer unit tests: exact exposure math, linear light, intake, coverage states, results.

FFmpeg-backed tests use tiny synthetic frames (tens of pixels, a few hundred frames at most).
They run in CI, which has the pinned FFmpeg; elsewhere they skip unless WEATHER_FFMPEG
points at a working binary.
"""

import asyncio
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path

import numpy as np
import prometheus_client
import pytest
from PIL import Image
from weather.pipeline import ffmpeg, gapfill, metrics, schedule, synthetic
from weather.pipeline.exposure import Geometry, coverage, supports
from weather.pipeline.finalize import (
    RESULT,
    gap_ranges,
    poster_frame,
    prepare,
    rendition_specs,
    slot_state,
)
from weather.pipeline.intake import (
    Candidate,
    ChunkIndex,
    Expected,
    FrameDeferred,
    IntakeError,
    instant,
    read_frame,
    select,
)
from weather.pipeline.light import to_linear, to_srgb
from weather.pipeline.recipe import SLATE_RGB, Recipe, from_environment
from weather.pipeline.render import SegmentJob, SegmentRenderer, file_sha256
from weather.pipeline.result import RenderResult
from weather.publish.model import ProductFile

W, H = 32, 16
T0 = datetime(2026, 10, 23, 15, 0, tzinfo=UTC)
NS = synthetic.NS


def ffmpeg_available() -> bool:
    try:
        return bool(ffmpeg.version())
    except ffmpeg.FFmpegError, OSError, subprocess.SubprocessError:
        return False


HAVE_FFMPEG = ffmpeg_available()
pytestmark = pytest.mark.usefixtures("decode_once")
needs_ffmpeg = pytest.mark.skipif(
    not HAVE_FFMPEG and os.environ.get("WEATHER_CI_IN_CLUSTER") != "1",
    reason="FFmpeg runs in CI (set WEATHER_FFMPEG to run locally)",
)


F = Fraction


# Linear light and exposure geometry ---------------------------------------------------------


def test_linear_light_mix_of_black_and_white_is_188_not_128() -> None:
    black, white = to_linear(np.array([0], dtype=np.uint8)), to_linear(np.array([255], np.uint8))
    mixed = to_srgb((black + white) / np.float32(2))
    assert int(mixed[0]) == 188
    assert (0 + 255) // 2 == 127  # the gamma-space mistake this guards against
    # The tables round-trip every 8-bit code exactly.
    codes = np.arange(256, dtype=np.uint8)
    assert np.array_equal(to_srgb(to_linear(codes)), codes)


def test_fractional_shutter_overlap_is_exact() -> None:
    g = Geometry(F(0), F(120), 10, F(1), 180)
    assert g.step == 12 and g.width == 6 and g.shutter(0) == (F(3), F(9))
    # One capture at 3.25 supports [2.75, 3.75): it covers 0.75 s of [3, 9).
    assert coverage(g, 0, supports(g, [F("3.25")])) == F(75, 600)
    # Contiguous 1 Hz captures cover the whole shutter.
    times = [F(t) + F(1, 2) for t in range(120)]
    assert all(coverage(g, k, supports(g, times)) == 1 for k in range(10))
    # 360 degrees doubles the width; the same captures still cover all of it.
    wide = replace(g, shutter_degrees=360)
    assert wide.width == 12 and coverage(wide, 3, supports(wide, times)) == 1


def test_missed_slots_leave_holes_instead_of_stretching_neighbours() -> None:
    g = Geometry(F(0), F(60), 6, F(1), 360)
    # Captures only at 0.5 and 9.5: frame 0's shutter [0, 10) gets 2 s, never 10.
    intervals = supports(g, [F("0.5"), F("9.5")])
    assert intervals == [(F(0), F(1)), (F(9), F(10))]
    assert coverage(g, 0, intervals) == F(1, 5)
    assert coverage(g, 1, intervals) == 0


def test_coverage_exactly_090_renders_and_08999_slates() -> None:
    g = Geometry(F(0), F(20), 2, F(1), 360)
    first = [F(t) + F(1, 2) for t in range(9)]
    second = [F(10 + t) + F(1, 2) for t in range(8)] + [F("18.499")]
    intervals = supports(g, first + second)
    assert coverage(g, 0, intervals) == F(9, 10)
    assert coverage(g, 1, intervals) == F(8999, 10000)
    threshold = Recipe(min_exposure_coverage=F(9, 10), version=1).min_exposure_coverage
    assert coverage(g, 0, intervals) >= threshold > coverage(g, 1, intervals)


def test_v2_renders_partial_coverage_and_ids_round_trip() -> None:
    """#144: v2 renders any frame with at least 1/4 exposure coverage; ids keep their meaning."""
    v2, v1 = Recipe(), Recipe(min_exposure_coverage=F(9, 10), version=1)
    assert (v2.id, v1.id) == ("ox2-t180", "ox1-t180")
    assert v2.min_exposure_coverage == F(1, 4) and v2.record()["recipe"] == "observed-exposure/v2"
    assert v1.record()["recipe"] == "observed-exposure/v1"
    for recipe in (v1, v2, Recipe(shutter_degrees=360), Recipe(min_exposure_coverage=F(1, 2))):
        again = Recipe.from_id(recipe.id, v2)
        assert again == recipe and again.id == recipe.id
    assert Recipe.from_id("ox1-t180", v2).min_exposure_coverage == F(9, 10)
    for bad in ("t360", "ox3-t180", "ox1-t200", "ox2-t180-c1o2"):
        with pytest.raises(ValueError):
            Recipe.from_id(bad, v2)


def test_half_open_boundaries_and_ownership() -> None:
    g = Geometry(F(100), F(220), 10, F(1), 180)
    with pytest.raises(ValueError):
        supports(g, [F(220)])  # a capture at b belongs to the next segment
    assert supports(g, [F(100)])[0][0] == F(100)  # supports never reach before a
    assert g.owned(0, 3) == (F(100), F(136)) and g.owned(9, 10) == (F(208), F(220))
    assert list(g.overlapping((F(100), F(220)))) == list(range(10))
    # Frame 0's shutter is [103, 109) and frame 1's is [115, 121).
    assert list(g.overlapping((F(110), F(114)))) == []
    assert list(g.overlapping((F(108), F(109)))) == [0]
    assert list(g.overlapping((F(109), F(115)))) == []
    assert list(g.overlapping((F(108), F("115.5")))) == [0, 1]
    frame = Candidate(F(220), F(220), F(220), "unknown", None, "a", Path("x"), "m", "0" * 64, 1)
    assert select([frame], F(100), F(220)).frames == []
    assert select([frame], F(220), F(340)).frames == [frame]


def test_shutter_default_and_selectable_angles_are_recorded() -> None:
    default = Recipe()
    assert default.shutter_degrees == 180 and default.record()["shutter_degrees"] == 180
    wide = from_environment({"WEATHER_PIPELINE_SHUTTER_DEGREES": "360"})
    assert wide.record()["shutter_degrees"] == 360 and wide.id != default.id
    assert Recipe(min_exposure_coverage=F(8, 10)).id != default.id
    assert default.id == Recipe(encoder="x", image="sha256:" + "a" * 64).id
    for bad in ({"WEATHER_PIPELINE_SHUTTER_DEGREES": "200"}, {"WEATHER_IMAGE_DIGEST": "latest"}):
        with pytest.raises(ValueError):
            from_environment(bad)


# Intake --------------------------------------------------------------------------------------


def candidate(
    slot: int, *, time: str | None = None, freshness: str = "unknown", **kw: object
) -> Candidate:
    values: dict[str, object] = dict(
        slot=F(slot),
        time=F(time) if time is not None else F(slot) + F(1, 10),
        upper=F(slot + 1),
        freshness=freshness,
        uncertainty_ms=None,
        attempt_id=f"a{slot}-{freshness}-{time}",
        chunk=Path("c.tar"),
        member="frames/x.jpg",
        sha256="0" * 64,
        size=1,
    )
    values.update(kw)
    return Candidate(**values)  # type: ignore[arg-type]


def test_duplicate_slots_keep_one_best_attempt() -> None:
    verified = candidate(10, freshness="verified", time="10.4")
    plausible = candidate(10, freshness="plausible", time="10.1", uncertainty_ms=1.0)
    unknown = candidate(10, time="10.0")
    window = select([unknown, plausible, verified], F(0), F(100))
    assert window.frames == [verified] and window.duplicates == 2
    tight = candidate(11, freshness="plausible", time="11.3", uncertainty_ms=5.0)
    loose = candidate(11, freshness="plausible", time="11.1", uncertainty_ms=50.0)
    assert select([loose, tight], F(0), F(100)).frames == [tight]
    early, late = candidate(12, time="12.1"), candidate(12, time="12.2")
    assert select([late, early], F(0), F(100)).frames == [early]
    # A rejected attempt never displaces an accepted one; an all-rejected slot keeps its reason.
    bad = candidate(13, reject="geometry")
    window = select([bad, candidate(13), candidate(14, reject="unknown_timing")], F(0), F(100))
    assert [c.slot for c in window.frames] == [F(13)]
    assert window.rejected == {F(14): (F("14.1"), "unknown_timing")}


def _expected(camera: str = "skycam_east", cadence_ms: int = 1000) -> Expected:
    return Expected(camera, cadence_ms, 0, W, H)


def _frames(seconds: range, offset_ns: int = 100_000_000, **kw: object) -> list[synthetic.Frame]:
    return [
        synthetic.Frame(
            int(T0.timestamp() + s) * NS,
            synthetic.jpeg(synthetic.sky(W, H, s)),
            offset_ns=offset_ns,
            **kw,  # type: ignore[arg-type]
        )
        for s in seconds
    ]


def test_gaps_come_from_grid_slots_and_a_sealed_frame_beats_a_loss_record(tmp_path: Path) -> None:
    loss = {
        "record_type": "loss_range",
        "failure_class": "persist_failed",
        "first_slot_id": "lost-0",
        "last_slot_id": "lost-9",
        "first_slot_at_utc": "2026-10-23T15:00:00.000000Z",
        "last_slot_at_utc": "2026-10-23T15:00:09.000000Z",
        "attempt_count": 10,
        "individual_details_lost": True,
    }
    # Slots 0-9 are reported lost by one incarnation but sealed by another.
    synthetic.write_chunks(tmp_path, "skycam_east", _frames(range(0, 10)), geometry=(W, H))
    synthetic.write_chunks(
        tmp_path,
        "skycam_east",
        _frames(range(20, 30)),
        geometry=(W, H),
        pod="second",
        extra_records=[loss],
    )
    index = ChunkIndex(tmp_path, _expected())
    start = instant("2026-10-23T15:00:00Z")
    index.refresh(start, start + 60)
    window = index.window(start, start + 60)
    assert {c.slot - start for c in window.frames} == set(range(10)) | set(range(20, 30))
    assert window.reported_losses == 10
    grid = _expected().grid(start, start + 60)
    assert len(grid) == 60 and grid[0] == start
    missing = {slot for slot in grid} - {c.slot for c in window.frames}
    assert len(missing) == 40  # gaps are grid slots without a frame, not the loss record


def test_strict_intake_rejects_unknown_timing_geometry_and_corrupt_tar(tmp_path: Path) -> None:
    synthetic.write_chunks(
        tmp_path,
        "skycam_east",
        _frames(range(0, 2), extra=(("capture_upper_bound", None), ("clock_discontinuity", True))),
        geometry=(W, H),
    )
    synthetic.write_chunks(
        tmp_path, "skycam_east", _frames(range(60, 62)), geometry=(W + 2, H), pod="other"
    )
    synthetic.write_chunks(
        tmp_path, "skycam_east", _frames(range(120, 122)), geometry=(W, H), phase_ms=500, pod="p"
    )
    good = synthetic.write_chunks(
        tmp_path, "skycam_east", _frames(range(180, 182)), geometry=(W, H), pod="good"
    )
    broken = good[0].with_name("broken.tar")
    data = bytearray(good[0].read_bytes())
    data[1024] ^= 0xFF  # inside the first frame member: its sha256 no longer matches
    broken.write_bytes(bytes(data))
    index = ChunkIndex(tmp_path, _expected())
    start = instant("2026-10-23T15:00:00Z")
    index.refresh(start, start + 300)
    window = index.window(start, start + 300)
    reasons = sorted({reason for _, reason in window.rejected.values()})
    assert reasons == ["geometry", "settings", "unknown_timing"]
    assert [c.slot - start for c in window.frames] == [180, 181]
    # #146: the index reads headers and the manifest only, so a corrupt frame body no longer
    # rejects its whole chunk; read_frame catches it when the frame is used.
    assert index.invalid == set()
    # #146: the refresh time is split into listing (scandir) and header parsing, per chunk.
    assert index.headers_parsed == len(index.chunks) > 0
    assert index.listing_seconds > 0 and index.header_seconds > 0
    corrupt = min(
        (c for chunk in index.chunks.values() for c in chunk.candidates if c.chunk == broken),
        key=lambda c: c.offset or 0,
    )
    with pytest.raises(IntakeError):
        read_frame(corrupt)
    assert tarfile.is_tarfile(good[0])
    # Bytes read later are re-verified against the sealed manifest.
    frame = min(
        (c for chunk in index.chunks.values() for c in chunk.candidates if c.chunk == good[0]),
        key=lambda c: c.offset or 0,
    )
    assert read_frame(frame)[:2] == b"\xff\xd8" and frame.offset is not None
    data = bytearray(frame.chunk.read_bytes())
    data[frame.offset + 10] ^= 0xFF
    frame.chunk.write_bytes(bytes(data))
    with pytest.raises(IntakeError):
        read_frame(frame)


def test_slot_coverage_maps_to_catalog_states() -> None:
    recipe = Recipe()
    assert slot_state(F(1), recipe) == ("published", None)
    assert slot_state(F(99, 100), recipe) == ("published", None)
    assert slot_state(F(98, 100), recipe) == ("partial", "partial_coverage")
    assert slot_state(F(90, 100), recipe) == ("partial", "partial_coverage")
    assert slot_state(F(8999, 10000), recipe) == ("partial", "low_coverage")
    assert slot_state(F(50, 100), recipe) == ("partial", "low_coverage")
    assert slot_state(F(4999, 10000), recipe) == ("unavailable", "insufficient_coverage")


def test_rendition_geometry_is_even_and_never_upscaled() -> None:
    specs = {s.role: (s.width, s.height) for s in rendition_specs(4096, 1856)}
    assert specs == {"native": (4096, 1856), "web": (1920, 870), "mobile": (1280, 580)}
    small = {s.role: (s.width, s.height) for s in rendition_specs(33, 17)}
    assert small == {"native": (32, 16), "web": (32, 16), "mobile": (32, 16)}


def test_rendition_quality_matches_the_bucket_capacity_plan() -> None:
    # Lowering a value makes every new video larger. Before changing one, redo the projection in
    # docs/operations/media.md ("Media bucket capacity").
    specs = {s.role: s.crf for s in rendition_specs(4096, 1856)}
    assert specs == {"native": 30, "web": 21, "mobile": 23}


def test_gap_ranges_and_poster_choice_avoid_slates() -> None:
    slates = [True, False, False, True, True, False, True]
    assert gap_ranges(slates) == [(0, 1), (3, 5), (6, 7)]
    assert poster_frame(slates) == 2  # nearest observed frame to the middle (3)
    assert poster_frame([True, True]) is None


def _result(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "camera": "skycam_east",
        "cycle_date": "2026-10-23",
        "segment": "daytime",
        "revision": 1,
        "frames": 10,
        "starts_at": "2026-10-23T13:00:00+00:00",
        "ends_at": "2026-10-23T23:00:00+00:00",
        "public_not_before": "2026-10-23T23:10:30+00:00",
        "state": "published",
        "reason": None,
        "recipe": Recipe().record(),
        "input_manifest_sha256": "a" * 64,
        "inputs": 5,
        "mezzanine_builds": [
            {"encoder": "ffmpeg version 9.0.2", "image": "unpinned", "first": 0, "last": 10}
        ],
        "slots": {
            "expected": 10,
            "accepted": 10,
            "fraction": 1.0,
            "rejected": {},
            "missing": 0,
            "duplicates": 0,
            "reported_losses": 0,
        },
        "exposure": {"rendered": 8, "gaps": [[2, 4]], "threshold": "9/10"},
        "renditions": [
            {"role": r, "width": 2, "height": 2, "frames": 10, "sha256": "b" * 64, "bytes": 1}
            for r in ("native", "web", "mobile")
        ],
        "posters": [
            {
                "role": "poster",
                "extension": "jpg",
                "width": 2,
                "height": 2,
                "frame": 5,
                "sha256": "c" * 64,
                "bytes": 1,
            }
        ],
        "sidecar_sha256": "d" * 64,
        "expected_revision": 0,
    }
    base.update(overrides)
    return base


def test_render_result_validates_and_refuses_inconsistent_records() -> None:
    RenderResult.model_validate(_result())
    poster = dict(_result()["posters"][0])  # type: ignore[index]
    bad = [
        {"posters": [{**poster, "frame": 3}]},  # a slate poster
        {"renditions": []},
        {"state": "unavailable", "reason": "insufficient_coverage"},  # media on unavailable
        {"public_not_before": "2026-10-23T23:05:00+00:00"},
        {"state": "partial"},  # no reason
        {"exposure": {"rendered": 9, "gaps": [[2, 4]], "threshold": "9/10"}},
        {"unexpected": True},
        {"mezzanine_builds": [{"encoder": "x", "image": "unpinned", "first": 0, "last": 9}]},
    ]
    for override in bad:
        with pytest.raises(ValueError):
            RenderResult.model_validate(_result(**override))
    RenderResult.model_validate(
        _result(state="unavailable", reason="insufficient_coverage", renditions=[], posters=[])
    )


# FFmpeg-backed -----------------------------------------------------------------------------


@needs_ffmpeg
def test_decode_rejects_corrupt_entropy_and_truncation() -> None:
    good = synthetic.jpeg(synthetic.sky(W, H, 1))
    assert len(ffmpeg.decode_jpeg(good, W, H) or b"") == W * H * 3
    assert ffmpeg.decode_jpeg(synthetic.corrupt_entropy(good), W, H) is None
    assert ffmpeg.decode_jpeg(good[: len(good) // 2], W, H) is None
    assert ffmpeg.decode_jpeg(good, W + 2, H) is None  # unexpected geometry


def _job(seconds: int, frames: int, kind: str = "daytime") -> SegmentJob:
    return SegmentJob(
        "skycam_east", date(2026, 10, 23), kind, 1, T0, T0 + timedelta(seconds=seconds), frames
    )


# The FFmpeg tests below pin v1's 0.90 exposure rule; v2 (#144) has its own test.
V1 = Recipe(min_exposure_coverage=F(9, 10), version=1)


def _renderer(staging: Path, job: SegmentJob, **kw: object) -> SegmentRenderer:
    recipe = kw.pop("recipe", V1)
    expected = _expected(cadence_ms=int(kw.pop("cadence_ms", 1000)))  # type: ignore[call-overload]
    return SegmentRenderer(
        job,
        staging=staging,
        expected=expected,
        recipe=recipe,  # type: ignore[arg-type]
        index=ChunkIndex(staging, expected),
        **kw,  # type: ignore[arg-type]
    )


FAR_FUTURE = Fraction(10**12)


@needs_ffmpeg
def test_linear_mix_through_the_renderer_and_coverage_slate_at_same_pts(tmp_path: Path) -> None:
    # Segment [T0, T0+20) with 2 frames at 360 degrees: shutters [0,10) and [10,20).
    white, black = synthetic.solid(W, H, 255), synthetic.solid(W, H, 0)
    first = [
        synthetic.Frame(
            int(T0.timestamp() + s) * NS, white if s % 2 else black, offset_ns=500_000_000
        )
        for s in range(9)
    ]
    second = [
        synthetic.Frame(int(T0.timestamp() + s) * NS, black, offset_ns=500_000_000)
        for s in range(10, 18)
    ] + [synthetic.Frame(int(T0.timestamp() + 18) * NS, black, offset_ns=499_000_000)]
    synthetic.write_chunks(tmp_path, "skycam_east", first + second, geometry=(W, H))
    renderer = _renderer(
        tmp_path,
        _job(20, 2),
        recipe=Recipe(shutter_degrees=360, min_exposure_coverage=F(9, 10), version=1),
    )
    renderer.advance(FAR_FUTURE)
    frames = renderer.metas[0]["frames"]
    assert [f["coverage"] for f in frames] == [0.9, 0.8999]
    assert [f["slate"] for f in frames] == [False, True]
    # Five black and four white seconds, averaged in linear light: 4/9 white.
    mixed = int(to_srgb(np.array([4 / 9], dtype=np.float32))[0])
    assert frames[0]["sha256"] == hashlib.sha256(bytes([mixed]) * (W * H * 3)).hexdigest()
    assert mixed > 255 * 4 // 9 + 40  # far brighter than a gamma-space mean
    decoded = ffmpeg.framehash(
        ffmpeg.concat_list(renderer.blocks_dir, renderer.block_paths()), concat=True
    )
    assert len(decoded.frames) == 2  # the slate keeps its own PTS; time never compresses


def _corpus(
    staging: Path, seconds: int, *, corrupt: set[int] = frozenset(), skip: range = range(0)
) -> None:
    frames = []
    for s in range(seconds):
        if s in skip:
            continue
        data = synthetic.jpeg(synthetic.sky(W, H, s))
        if s in corrupt:
            data = synthetic.corrupt_entropy(data)
        frames.append(synthetic.Frame(int(T0.timestamp() + s) * NS, data))
    synthetic.write_chunks(staging, "skycam_east", frames, geometry=(W, H))


def _decoded(renderer: SegmentRenderer) -> tuple[str, ...]:
    return ffmpeg.framehash(
        ffmpeg.concat_list(renderer.blocks_dir, renderer.block_paths()), concat=True
    ).hashes


@needs_ffmpeg
def test_block_size_and_kill_resume_give_identical_decoded_frames(tmp_path: Path) -> None:
    job = _job(240, 120)
    reference_root = tmp_path / "reference"
    _corpus(reference_root, 240, skip=range(100, 130))
    reference = _renderer(reference_root, job)
    assert reference.advance(FAR_FUTURE) == 2
    expected = _decoded(reference)
    assert len(expected) == 120

    def clone(name: str) -> Path:
        root = tmp_path / name
        root.mkdir()
        shutil.copytree(reference_root / "sealed", root / "sealed")
        return root

    small = _renderer(clone("small"), job, block=7)
    small.advance(FAR_FUTURE)
    assert _decoded(small) == expected

    killed_root = clone("killed")

    class Killed(Exception):
        pass

    def kill(last: int) -> None:
        if last >= 49:
            raise Killed

    first = _renderer(killed_root, job, block=49, after_block=kill)
    with pytest.raises(Killed):
        first.advance(FAR_FUTURE)
    # A torn block from the dead process is discarded on restart.
    (first.blocks_dir / ".tmp-00049.mkv").write_bytes(b"partial")
    resumed = _renderer(killed_root, job, block=13)
    assert resumed.rendered == 49
    resumed.advance(FAR_FUTURE)
    assert _decoded(resumed) == expected
    assert [frame for meta in resumed.metas for frame in meta["frames"]] == [
        frame for meta in reference.metas for frame in meta["frames"]
    ]
    assert [(meta["first"], meta["last"]) for meta in resumed.metas] == [
        (0, 49),
        (49, 62),
        (62, 75),
        (75, 88),
        (88, 101),
        (101, 114),
        (114, 120),
    ]
    assert not list(resumed.blocks_dir.glob(".tmp-*"))


@needs_ffmpeg
def test_corrupt_frames_are_per_slot_rejects_and_never_abort(tmp_path: Path) -> None:
    _corpus(tmp_path, 240, corrupt={3, 7, 200})
    renderer = _renderer(tmp_path, _job(240, 120))
    renderer.advance(FAR_FUTURE)
    assert renderer.complete
    verdicts = {k: v for meta in renderer.metas for k, v in meta["slots"].items()}
    assert sorted(v for v in verdicts.values() if v != "ok") == ["decode", "decode", "decode"]
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.slots.rejected == {"decode": 3}
    assert prepared.result.slots.accepted == 237
    # 237 of 240 grid slots is 98.75%: partial, and corrupt frames never reach a poster.
    assert (prepared.result.state, prepared.result.reason) == ("partial", "partial_coverage")
    assert all(
        not first <= poster.frame < last
        for poster in prepared.result.posters
        for first, last in prepared.result.exposure.gaps
    )


@needs_ffmpeg
def test_invalid_mezzanine_does_not_advance_release_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    _corpus(tmp_path, 24)
    renderer = _renderer(tmp_path, _job(24, 12), block=6)
    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    through = renderer.released_through()
    first_block = renderer.block_paths()[0].read_bytes()

    def validate_truncated(path: Path, count: int) -> None:
        path.write_bytes(path.read_bytes()[:100])
        ffmpeg.validate_block(path, count)

    with monkeypatch.context() as patch:
        patch.setattr(render_module, "validate_block", validate_truncated)
        with pytest.raises(ffmpeg.FFmpegError, match="block_decode"):
            renderer.advance(FAR_FUTURE, limit=1)

    assert renderer.released_through() == through
    assert renderer.rendered == 6
    assert renderer.block_paths()[0].read_bytes() == first_block
    assert not (renderer.blocks_dir / "00006.json").exists()
    assert not (renderer.blocks_dir / "00006.mkv").exists()
    assert not list(renderer.blocks_dir.glob(".tmp-*"))
    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    assert renderer.complete
    with pytest.raises(ffmpeg.FFmpegError, match="block_decode"):
        ffmpeg.validate_block(renderer.block_paths()[-1], 7)


class _RawBlock:
    """A stand-in for BlockEncoder that needs no FFmpeg: the raw frames, one after the other."""

    def __init__(self, path: Path, width: int, height: int) -> None:
        self._file = path.open("wb")

    def write(self, frame: bytes) -> None:
        self._file.write(frame)

    def close(self) -> None:
        self._file.close()

    abort = close


@pytest.fixture
def raw_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the real commit protocol without a codec process or capture corpus."""
    from weather.pipeline import render as render_module

    monkeypatch.setattr(render_module, "BlockEncoder", _RawBlock)

    def validate(path: Path, count: int) -> None:
        assert path.stat().st_size == count * W * H * 3

    monkeypatch.setattr(render_module, "validate_block", validate)


@pytest.mark.usefixtures("raw_blocks")
def test_existing_durable_block_and_metadata_are_never_replaced(tmp_path: Path) -> None:
    renderer = _renderer(tmp_path, _job(24, 12), block=6)
    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    before = {p.name: p.read_bytes() for p in renderer.blocks_dir.iterdir()}
    metas = list(renderer.metas)
    through = renderer.released_through()
    # A stale reader may try the same range with different pixels and provenance.
    renderer.slate = bytes([123]) * (W * H * 3)
    renderer.recipe = replace(renderer.recipe, encoder="different encoder")
    with pytest.raises(FileExistsError, match="Durable block already exists"):
        renderer.render_block(0, 6)
    assert {p.name: p.read_bytes() for p in renderer.blocks_dir.iterdir()} == before
    assert renderer.metas == metas
    assert renderer.released_through() == through


@pytest.mark.usefixtures("raw_blocks")
def test_block_link_refuses_a_target_appearing_after_the_absence_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    renderer = _renderer(tmp_path, _job(24, 12), block=6)
    target = renderer.blocks_dir / "00000.mkv"
    durable_write = render_module.durable_write

    def competing_commit(path: Path, data: bytes) -> None:
        durable_write(path, data)
        target.write_bytes(b"already committed by another writer")

    monkeypatch.setattr(render_module, "durable_write", competing_commit)
    with pytest.raises(FileExistsError):
        renderer.advance(FAR_FUTURE, limit=1)
    assert target.read_bytes() == b"already committed by another writer"
    assert renderer.metas == []
    assert renderer.released_through() is None


@pytest.mark.usefixtures("raw_blocks")
@pytest.mark.parametrize("linked", [False, True], ids=["metadata-only", "block-linked"])
def test_restart_uses_the_block_link_as_commit_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    from weather.pipeline import render as render_module

    renderer = _renderer(tmp_path, _job(24, 12), block=6)
    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    first = {p.name: p.read_bytes() for p in renderer.blocks_dir.iterdir()}
    through = renderer.released_through()
    link = os.link

    class Killed(BaseException):
        pass

    def kill_at_link(source: Path, target: Path) -> None:
        if linked:
            link(source, target)
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(render_module.os, "link", kill_at_link)
        with pytest.raises(Killed):
            renderer.advance(FAR_FUTURE, limit=1)
    pending = renderer.blocks_dir / "00006.json"
    assert pending.exists()
    assert (renderer.blocks_dir / "00006.mkv").exists() is linked
    assert renderer.rendered == 6 and renderer.released_through() == through
    assert list(renderer.blocks_dir.glob(".tmp-*"))

    resumed = _renderer(tmp_path, renderer.job, block=6)
    assert resumed.rendered == (12 if linked else 6)
    assert not list(resumed.blocks_dir.glob(".tmp-*"))
    # A metadata-only block must be rebuilt, not mistaken for released input.
    resumed.slate = bytes([123]) * (W * H * 3)
    assert resumed.advance(FAR_FUTURE) == (0 if linked else 1)
    assert resumed.complete and resumed.released_through() == resumed.geometry.end
    assert {name: (resumed.blocks_dir / name).read_bytes() for name in first} == first
    expected = (renderer.slate if linked else resumed.slate) * 6
    assert (resumed.blocks_dir / "00006.mkv").read_bytes() == expected
    persisted = json.loads(pending.read_text())
    assert persisted["mkv_sha256"] == hashlib.sha256(expected).hexdigest()
    frame_hash = hashlib.sha256(renderer.slate if linked else resumed.slate).hexdigest()
    assert [frame["sha256"] for frame in persisted["frames"]] == [frame_hash] * 6
    assert [frame["sha256"] for frame in resumed.metas[-1]["frames"]] == [frame_hash] * 6
    assert [(meta["first"], meta["last"]) for meta in resumed.metas] == [(0, 6), (6, 12)]


def test_block_read_back_with_other_bytes_is_discarded_and_rendered_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block becomes durable only as the bytes the staging share returns. When they differ from
    the bytes written, nothing is committed and no input is released, so the retry can still
    render it."""
    from weather.pipeline import render as render_module

    judged: list[bytes] = []
    monkeypatch.setattr(render_module, "BlockEncoder", _RawBlock)
    monkeypatch.setattr(
        render_module,
        "decode_jpeg",
        lambda data, width, height: Image.open(io.BytesIO(data)).convert("RGB").tobytes(),
    )
    monkeypatch.setattr(
        render_module, "validate_block", lambda path, count: judged.append(path.read_bytes())
    )

    class Stage:
        committed: list[tuple[int, int]] = []

        def frame(self, *args: object) -> None:
            pass

        def commit(self, job: SegmentJob, first: int, last: int) -> None:
            self.committed.append((first, last))

    stage = Stage()
    _corpus(tmp_path, 24)
    renderer = _renderer(tmp_path, _job(24, 12), block=6, stages=(stage,))
    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    through = renderer.released_through()
    refused = metrics.READBACK_FAILURES.labels("skycam_east")
    before = refused._value.get()

    def flip_one_bit(path: Path) -> None:
        # What the server returns once the cached pages are gone.
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0x08
        path.write_bytes(data)

    with monkeypatch.context() as patch:
        patch.setattr(render_module, "drop_cached", flip_one_bit)
        with pytest.raises(render_module.BlockReadbackError) as error:
            renderer.advance(FAR_FUTURE, limit=1)
    assert error.value.stage == "block_readback"
    assert refused._value.get() == before + 1
    assert renderer.released_through() == through and renderer.rendered == 6
    assert sorted(p.name for p in renderer.blocks_dir.iterdir()) == ["00000.json", "00000.mkv"]
    assert stage.committed == [(0, 6)] and len(judged) == 1

    assert renderer.advance(FAR_FUTURE, limit=1) == 1
    assert renderer.complete and stage.committed == [(0, 6), (6, 12)]
    stored = [path.read_bytes() for path in renderer.block_paths()]
    assert judged == stored
    assert [m["mkv_sha256"] for m in renderer.metas] == [
        hashlib.sha256(data).hexdigest() for data in stored
    ]


@needs_ffmpeg
def test_finalize_validates_renditions_posters_sidecar_and_resumes_identically(
    tmp_path: Path,
) -> None:
    _corpus(tmp_path, 240, skip=range(150, 152))
    renderer = _renderer(tmp_path, _job(240, 120))
    renderer.advance(FAR_FUTURE)
    weather = {"interval": {}, "source": "aggregates/v1", "items": []}
    prepared = prepare(renderer, weather=weather, expected_revision=0)
    result = prepared.result
    assert result.state == "published" and result.frames == 120
    assert sorted(r.role for r in result.renditions) == ["mobile", "native", "web"]
    assert {p.extension for p in result.posters} == {"jpg", "webp"}
    for rendition in result.renditions:
        ffmpeg.validate_rendition(
            renderer.directory / "out" / f"{rendition.role}.mp4",
            ffmpeg.Expect(120, rendition.width, rendition.height),
        )
    sidecar = prepared.sidecar
    assert sidecar["time_map"]["terminal_ticks"] == 120_000
    assert sidecar["time_map"]["source_step_seconds"] == {"numerator": 2, "denominator": 1}
    assert len(sidecar["coverage"]["exposure"]["frames"]) == 120
    assert sidecar["weather"] == weather
    assert sidecar["provenance"]["shutter_degrees"] == 180
    # The public pieces pass #18's sidecar rules and name no input frame, address or secret.
    data = ProductFile.sidecar(sidecar).data or b""
    public = data.decode() + json.dumps(result.model_dump(mode="json"))
    for meta in renderer.metas:
        for _, frame_hash in meta["inputs"]:
            assert frame_hash not in public
    for private in ("127.0.0.1", "synthetic", "password", "latitude", "longitude", "/sealed/"):
        assert private not in public
    # The embargo follows the latest plausible capture, never the segment end alone.
    assert result.public_not_before >= result.ends_at + timedelta(seconds=630)
    # Kill after validation: the same result is reused byte for byte.
    first_bytes = (renderer.directory / RESULT).read_bytes()
    assert prepare(renderer, weather=None, expected_revision=5).result == result
    # Kill during finalize: outputs are rebuilt from the same mezzanine, hash-identical.
    (renderer.directory / RESULT).unlink()
    shutil.rmtree(renderer.directory / "out")
    again = prepare(renderer, weather=weather, expected_revision=0)
    assert (renderer.directory / RESULT).read_bytes() == first_bytes
    assert again.result == result


def test_ffmpeg_children_cap_decoder_threads_and_fix_the_mmap_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #371: an uncapped H.264 decoder runs one frame thread per visible CPU (16 at most), each
    # holding 4096x1856 frames, and glibc's dynamic mmap threshold leaves freed frame buffers
    # in per-thread heaps.
    class Captured(Exception):
        pass

    started: list[tuple[list[str], dict[str, str]]] = []

    def record(command: list[str], *args: object, **kwargs: object) -> None:
        started.append((list(command), kwargs.get("env")))  # type: ignore[arg-type]
        raise Captured

    monkeypatch.setenv("WEATHER_FFMPEG", "/usr/bin/ffmpeg-under-test")
    monkeypatch.setattr(ffmpeg.subprocess, "run", record)
    monkeypatch.setattr(ffmpeg.subprocess, "Popen", record)
    concat = tmp_path / "mezzanine.ffconcat"
    native = tmp_path / "native.mp4"
    spec = rendition_specs(W, H)[0]
    finalize_decoders = (
        lambda: ffmpeg.encode_renditions(concat, 2, [(spec, native)]),
        lambda: ffmpeg.MezzanineReader(concat, W, H),
        lambda: ffmpeg.framehash(concat, concat=True),
        lambda: ffmpeg.framehash(native),
        lambda: ffmpeg.extract_frame(native, 1, W, H),
    )
    others = (
        lambda: ffmpeg.version(),
        lambda: ffmpeg.decode_jpeg(b"", W, H),
        lambda: ffmpeg.BlockEncoder(tmp_path / "block.mkv", W, H),
        lambda: ffmpeg.validate_block(tmp_path / "block.mkv", 1),
        lambda: ffmpeg.encode_renditions(concat, 2, [(spec, native)], raw=(W, H), feed=[]),
    )
    for call in (*finalize_decoders, *others):
        with pytest.raises(Captured):
            call()
    assert len(started) == len(finalize_decoders) + len(others)
    for command, _ in started[: len(finalize_decoders)]:
        inputs = command[: command.index("-i")]
        assert inputs[inputs.index("-threads") + 1] == ffmpeg.DECODE_THREADS
    for _, env in started:
        assert env["MALLOC_MMAP_THRESHOLD_"] == str(1 << 20)
        assert env["WEATHER_FFMPEG"] == "/usr/bin/ffmpeg-under-test"  # the rest is inherited


@needs_ffmpeg
def test_capped_decoders_and_fixed_mmap_threshold_keep_every_output_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    specs = rendition_specs(W, H)
    # Both times FFmpeg makes everything itself, the decoded captures included.
    monkeypatch.setattr(render_module, "decode_jpeg", ffmpeg.decode_jpeg)

    def outputs(tag: str) -> dict[str, str]:
        staging = tmp_path / tag
        _corpus(staging, 240, skip=range(150, 152))
        renderer = _renderer(staging, _job(240, 120))
        renderer.advance(FAR_FUTURE)
        concat = ffmpeg.concat_list(renderer.blocks_dir, renderer.block_paths())
        out = staging / "out"
        out.mkdir()
        ffmpeg.encode_renditions(concat, 120, [(s, out / f"{s.role}.mp4") for s in specs])
        found = {s.role: file_sha256(out / f"{s.role}.mp4") for s in specs}
        frames = hashlib.sha256()
        for frame in ffmpeg.MezzanineReader(concat, W, H):
            frames.update(frame)
        found["mezzanine"] = frames.hexdigest()
        found["blocks"] = hashlib.sha256("".join(_decoded(renderer)).encode()).hexdigest()
        found["block_frames"] = json.dumps([m["frames"] for m in renderer.metas])
        return found

    changed = outputs("changed")
    # FFmpeg's automatic thread count and glibc's default allocator: the pipeline before #371.
    monkeypatch.setattr(ffmpeg, "DECODE_THREADS", "0")
    monkeypatch.setattr(ffmpeg, "MALLOC_ENV", {})
    assert outputs("before") == changed


@needs_ffmpeg
def test_low_coverage_segment_is_unavailable_without_media(tmp_path: Path) -> None:
    _corpus(tmp_path, 240, skip=range(0, 130))
    renderer = _renderer(tmp_path, _job(240, 120))
    renderer.advance(FAR_FUTURE)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert (prepared.result.state, prepared.result.reason) == (
        "unavailable",
        "insufficient_coverage",
    )
    assert prepared.files == () and not (renderer.directory / "out" / "native.mp4").exists()


def _encode(tmp_path: Path, frames: int, width: int, height: int, *, movie: bool = True) -> Path:
    raw = tmp_path / f"{width}x{height}.rgb"
    raw.write_bytes(
        b"".join(
            np.roll(synthetic.sky(width, height, 3), k, axis=1).tobytes() for k in range(frames)
        )
    )
    out = tmp_path / f"{width}x{height}-{movie}.mp4"
    command = [
        ffmpeg.binary(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-framerate", "60",
        "-i", str(raw), "-vf",
        "format=yuv420p,setsar=1,setparams=range=tv:color_primaries=bt709:color_trc=bt709"
        ":colorspace=bt709",
        "-c:v", "libx264", "-frames:v", str(frames), "-fps_mode", "cfr", "-r", "60", "-an",
        "-video_track_timescale", "60000",
        *(["-movie_timescale", "60000"] if movie else []),
        "-movflags", "+faststart+write_colr", "-f", "mp4", str(out),
    ]  # fmt: skip
    subprocess.run(command, check=True, timeout=120)
    return out


@needs_ffmpeg
def test_validator_passes_n120_and_native_geometry_and_fails_default_movie_timescale(
    tmp_path: Path,
) -> None:
    good = ffmpeg.validate_rendition(_encode(tmp_path, 120, 64, 30), ffmpeg.Expect(120, 64, 30))
    assert len(good.frames) == 120
    native = _encode(tmp_path, 3, 4096, 1856)
    assert len(ffmpeg.validate_rendition(native, ffmpeg.Expect(3, 4096, 1856)).frames) == 3
    default = _encode(tmp_path, 120, 64, 30, movie=False)
    with pytest.raises(ffmpeg.ValidationError) as failure:
        ffmpeg.validate_rendition(default, ffmpeg.Expect(120, 64, 30))
    assert failure.value.reason == "movie_timescale"
    for expect, reason in (
        (ffmpeg.Expect(119, 64, 30), "sample_timing"),
        (ffmpeg.Expect(120, 66, 30), "geometry"),
    ):
        with pytest.raises(ffmpeg.ValidationError) as failure:
            ffmpeg.validate_rendition(tmp_path / "64x30-True.mp4", expect)
        assert failure.value.reason == reason
    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes((tmp_path / "64x30-True.mp4").read_bytes()[:500])
    with pytest.raises(ffmpeg.ValidationError):
        ffmpeg.validate_rendition(truncated, ffmpeg.Expect(120, 64, 30))


def test_schedule_job_without_the_site_secret_fails_visibly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    from weather.db.jobs import Job
    from weather.pipeline import metrics, schedule
    from weather.scheduler.registry import JobContext
    from weather.timemodel import ScheduleError

    monkeypatch.setenv("WEATHER_SITE_FILE", str(tmp_path / "absent" / "site.json"))
    job = Job(uuid4(), schedule.SCHEDULE_KIND, {"start": "2026-10-24"}, T0, 1)
    before = metrics.SCHEDULE_FAILURES.labels("site")._value.get()
    with pytest.raises(ScheduleError):
        asyncio.run(schedule.schedule_job(JobContext(None, job)))  # type: ignore[arg-type]
    assert metrics.SITE_CONFIGURED._value.get() == 0
    assert metrics.SCHEDULE_FAILURES.labels("site")._value.get() == before + 1
    assert schedule.hour_key(T0 + timedelta(minutes=59)) == "2026-10-23T15Z"


def test_pipeline_deployments_run_with_only_their_inputs() -> None:
    import yaml

    root = Path(__file__).resolve().parents[2] / "deploy/k8s"
    kustomization = yaml.safe_load((root / "kustomization.yaml").read_text())
    assert "pipeline" in kustomization["resources"]
    app_pin = next(i["digest"] for i in kustomization["images"] if i["name"] == "weather-app")
    assert app_pin.startswith("sha256:")
    deployments = list(yaml.safe_load_all((root / "pipeline/deployments.yaml").read_text()))
    # weather#223: WEATHER_IMAGE_DIGEST has one source, the weather-app pin. A kustomize
    # replacement copies each pipeline container's resolved image digest into its env;
    # ci/manifests.sh checks the rendered values equal the pin.
    replaced = {
        r["source"]["name"]
        for r in kustomization["replacements"]
        if r["source"]["kind"] == "Deployment"
        and r["source"]["fieldPath"] == "spec.template.spec.containers.[name=pipeline].image"
        and r["source"]["options"] == {"delimiter": "@", "index": 1}
        and r["targets"]
        == [
            {
                "select": {"kind": "Deployment", "name": r["source"]["name"]},
                "fieldPaths": [
                    "spec.template.spec.containers.[name=pipeline].env.[name=WEATHER_IMAGE_DIGEST].value"
                ],
            }
        ]
    }
    policy = yaml.safe_load((root / "pipeline/network-policy.yaml").read_text())
    assert {d["metadata"]["name"] for d in deployments} == {
        "pipeline-skycam-east",
        "pipeline-skycam-west",
        "pipeline-frontyard-1",
    }
    for deployment in deployments:
        spec = deployment["spec"]["template"]["spec"]
        assert deployment["spec"]["replicas"] == 1
        assert spec["priorityClassName"] == "estate-app"
        env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
        # RenderResult records the image that rendered; the replacement sets it to the app pin.
        assert spec["containers"][0]["image"] == "weather-app"
        assert env["WEATHER_IMAGE_DIGEST"] == "set-by-kustomize-replacement"
        assert deployment["metadata"]["name"] in replaced
        labels = deployment["spec"]["template"]["metadata"]["labels"]
        assert policy["spec"]["podSelector"]["matchLabels"].items() <= labels.items()
        assert spec["automountServiceAccountToken"] is False
        container = spec["containers"][0]
        assert container["securityContext"]["readOnlyRootFilesystem"] is True
        assert container["command"] == [
            "weather",
            "pipeline",
            "run",
            "--camera",
            deployment["metadata"]["name"].removeprefix("pipeline-").replace("-", "_"),
        ]
        # Staging cleanup is enabled for every camera.
        env = {e["name"]: e.get("value") for e in container["env"]}
        assert env["WEATHER_CLEANUP_ENABLED"] == "true"
        assert not any(name.startswith(("WEATHER_GC_", "WEATHER_RETENTION")) for name in env)
        secrets = {
            source["secret"]["name"]
            for volume in spec["volumes"]
            for source in volume.get("projected", {}).get("sources", [])
        }
        # Both the pipelines and media-maintenance use the originals store.
        assert secrets == {
            "weather-pg-worker",
            "weather-pg-ca",
            "weather-media-s3-writer-v2",
            "weather-originals-s3-writer-v2",
        }
        claims = {
            v["persistentVolumeClaim"]["claimName"]
            for v in spec["volumes"]
            if "persistentVolumeClaim" in v
        }
        assert claims == {"weather-staging"}
        # Each pod mounts only its own camera's staging directories (#19).
        camera = container["command"][-1]
        mounts = {
            (m["mountPath"], m.get("subPath"))
            for m in container["volumeMounts"]
            if m["name"] == "staging"
        }
        assert mounts == {
            (f"/staging/{d}/{camera}", f"{d}/{camera}")
            for d in ("sealed", "tmp", "render", "previews")
        }
    # A CPU limit throttles the encoder and the capture while the node has idle cores (weather#434).
    collectors = [
        yaml.safe_load((root / f"capture/{name}.yaml").read_text())
        for name in ("frontyard-1", "skycam-east", "skycam-west")
    ]
    for workload in (*deployments, *collectors):
        resources = workload["spec"]["template"]["spec"]["containers"][0]["resources"]
        assert "cpu" in resources["requests"] and "cpu" not in resources["limits"]
    # The pipeline writes render/ on the share the collectors write sealed/ to, as them.
    collector = collectors[1]
    identity = {
        k: collector["spec"]["template"]["spec"]["securityContext"][k]
        for k in ("runAsUser", "runAsGroup", "fsGroup")
    }
    for deployment in deployments:
        context = deployment["spec"]["template"]["spec"]["securityContext"]
        assert {k: context[k] for k in identity} == identity
    egress_ports = {p["port"] for rule in policy["spec"]["egress"] for p in rule["ports"]}
    assert egress_ports == {5432, 53, 443, 8443}
    bench = yaml.safe_load((root / "pipeline/bench-job.yaml").read_text())
    assert bench["metadata"]["labels"]["estate.vallery.net/disposable"] == "true"
    assert "volumes" in bench["spec"]["template"]["spec"]
    assert not any(
        "secret" in v or "projected" in v for v in bench["spec"]["template"]["spec"]["volumes"]
    )
    guardrails = list(yaml.safe_load_all((root / "guardrails.yaml").read_text()))
    (limit_range,) = [d for d in guardrails if d and d["kind"] == "LimitRange"]
    (item,) = [i for i in limit_range["spec"]["limits"] if i["type"] == "Container"]
    # A default or a maximum for CPU would become the limit of every container that sets none,
    # and a CPU limit in the quota would refuse such a container.
    assert "cpu" not in item["default"] and "cpu" not in item["max"]
    (quota,) = [d for d in guardrails if d and d["kind"] == "ResourceQuota"]
    assert "limits.cpu" not in quota["spec"]["hard"]
    # The namespace LimitRange refuses a bench container above its per-container maximum.
    (container,) = bench["spec"]["template"]["spec"]["containers"]
    limits = container["resources"]["limits"]
    gib = int(item["max"]["memory"].removesuffix("Gi"))
    assert int(limits["memory"].removesuffix("Gi")) <= gib


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _frames_at(
    start: datetime, seconds: range, offset_ns: int = 100_000_000
) -> list[synthetic.Frame]:
    """One frame per slot second in `seconds` (use a range step for slower cadences)."""
    return [
        synthetic.Frame(
            int(start.timestamp() + s) * NS,
            synthetic.jpeg(synthetic.sky(W, H, s)),
            offset_ns=offset_ns,
        )
        for s in seconds
    ]


def test_refresh_reads_every_hour_a_window_touches(tmp_path: Path) -> None:
    """A window from 10:58 to 11:11 must read the 11Z directory too (start minute > end)."""
    start = _at("2026-10-23T10:55:00+00:00")
    synthetic.write_chunks(
        tmp_path, "skycam_east", _frames_at(start, range(0, 1200)), geometry=(W, H)
    )
    assert sorted(p.name for p in (tmp_path / "sealed/skycam_east").iterdir()) == [
        "2026-10-23T10Z",
        "2026-10-23T11Z",
    ]
    index = ChunkIndex(tmp_path, _expected())
    lo, hi = instant("2026-10-23T10:58:00Z"), instant("2026-10-23T11:11:00Z")
    index.refresh(lo, hi)
    window = index.window(lo, hi)
    assert len(window.frames) == 13 * 60
    assert window.frames[-1].slot == hi - 1


def test_the_event_loop_runs_while_the_first_index_refresh_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Previews, cleanup and database connections share the loop with the first refresh, which
    can read chunk headers for a minute after a restart (#473)."""
    from weather.pipeline.worker import PipelineConfig, Worker

    now = _at("2026-10-23T10:55:00+00:00")
    ends = now + timedelta(seconds=120)
    job = SegmentJob("skycam_east", date(2026, 10, 23), "daytime", 1, now, ends, 120)
    row = schedule.SegmentRow(id=uuid.uuid4(), state="processing", job=job)

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return [row]

    monkeypatch.setattr(schedule, "active", active)
    monkeypatch.setattr(SegmentRenderer, "advance", lambda *_, **__: 0)
    config = PipelineConfig("skycam_east", tmp_path, _expected(), Recipe())
    worker = Worker(config, None, None, None)  # type: ignore[arg-type]
    refreshing, other_ran = threading.Event(), threading.Event()
    in_time: list[bool] = []

    def refresh(*_: object) -> list[object]:
        refreshing.set()
        in_time.append(other_ran.wait(5))  # blocks until the other task has run
        return []

    monkeypatch.setattr(worker.index, "refresh", refresh)

    async def scenario() -> None:
        step = asyncio.create_task(worker.step(now))
        while not refreshing.is_set() and not step.done():
            await asyncio.sleep(0.001)
        other_ran.set()
        await step

    asyncio.run(scenario())
    assert in_time == [True]


def test_unavailable_video_needs_no_assets_but_others_do() -> None:
    from weather.publish.model import Product, ProductError

    def video(state: str, reason: str | None) -> Product:
        return Product.video(
            camera_id="skycam_west",
            cycle_date=date(2026, 10, 23),
            segment="daytime",
            starts_at=T0,
            ends_at=T0 + timedelta(hours=1),
            frames=10,
            public_not_before=T0 + timedelta(hours=1, seconds=630),
            state=state,  # type: ignore[arg-type]
            reason=reason,
            files=(),
        )

    video("unavailable", "deadline_missed").validate()
    for state, reason in (("published", None), ("partial", "low_coverage")):
        with pytest.raises(ProductError):
            video(state, reason).validate()


@needs_ffmpeg
def test_an_io_error_aborts_the_block_for_retry_instead_of_a_changed_hole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import intake as intake_module

    _corpus(tmp_path, 120)
    renderer = _renderer(tmp_path, _job(120, 60))
    real = intake_module.read_frame
    calls = {"n": 0}

    def flaky(candidate: Candidate) -> bytes:
        calls["n"] += 1
        if calls["n"] == 5:
            raise OSError(5, "Input/output error")
        return real(candidate)

    monkeypatch.setattr(intake_module, "read_frame", flaky)
    with pytest.raises(OSError):
        renderer.advance(FAR_FUTURE)
    assert renderer.metas == [] and not list(renderer.blocks_dir.glob(".tmp-*"))
    renderer.advance(FAR_FUTURE)
    verdicts = {v for meta in renderer.metas for v in meta["slots"].values()}
    assert verdicts == {"ok"}


class _FlakyReads:
    """`read_frame` whose next reads of chosen slots (seconds after T0) fail as listed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, plan: dict[int, list[Exception]]) -> None:
        from weather.pipeline import intake as intake_module

        self.plan = plan
        self.reads: list[int] = []
        self.events: list[int | Path] = []  # reads by second, cache drops by path
        real = intake_module.read_frame

        def read(candidate: Candidate) -> bytes:
            second = int(candidate.slot) - int(T0.timestamp())
            self.reads.append(second)
            self.events.append(second)
            if self.plan.get(second):
                raise self.plan[second].pop(0)
            return real(candidate)

        monkeypatch.setattr(intake_module, "read_frame", read)
        monkeypatch.setattr(intake_module, "drop_cached", self.events.append)


def _mismatches(count: int) -> list[Exception]:
    return [IntakeError("Frame member changed after sealing") for _ in range(count)]


def _lost(product: str = "film") -> float:
    return metrics.FRAMES_LOST.labels("skycam_east", product)._value.get()


def _verdicts(renderer: SegmentRenderer) -> list[str]:
    return [v for meta in renderer.metas for v in meta["slots"].values()]


@pytest.fixture
def plain_decode(
    decode_once: None, raw_blocks: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    monkeypatch.setattr(
        render_module,
        "decode_jpeg",
        lambda data, width, height: Image.open(io.BytesIO(data)).convert("RGB").tobytes(),
    )


@pytest.mark.usefixtures("plain_decode")
def test_a_frame_that_fails_verification_once_is_read_again_and_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _corpus(tmp_path, 24)
    reads = _FlakyReads(monkeypatch, {5: _mismatches(1)})
    failures = metrics.FRAME_VERIFY_FAILURES.labels("skycam_east", "film")
    before, lost = failures._value.get(), _lost()
    renderer = _renderer(tmp_path, _job(24, 12))
    assert renderer.advance(FAR_FUTURE) == 1
    # The second read follows at once, after this node's cached pages of the chunk were dropped.
    (chunk,) = (tmp_path / "sealed" / "skycam_east").rglob("*.tar")
    assert reads.events[5:8] == [5, chunk, 5]
    assert sum(isinstance(event, Path) for event in reads.events) == 1
    assert _verdicts(renderer) == ["ok"] * 24
    assert failures._value.get() == before + 1 and _lost() == lost


@pytest.mark.usefixtures("plain_decode")
def test_a_frame_that_fails_a_whole_pass_defers_the_block_and_is_then_rendered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _corpus(tmp_path, 24)
    # An I/O error in between uses up nothing.
    plan = {5: [*_mismatches(2), OSError(5, "Input/output error")]}
    _FlakyReads(monkeypatch, plan)
    renderer = _renderer(tmp_path, _job(24, 12))
    lost = _lost()
    for error in (FrameDeferred, OSError):
        with pytest.raises(error):
            renderer.advance(FAR_FUTURE)
        assert renderer.metas == [] and not list(renderer.blocks_dir.iterdir())
    assert renderer.advance(FAR_FUTURE) == 1
    assert _verdicts(renderer) == ["ok"] * 24 and _lost() == lost


@pytest.mark.usefixtures("plain_decode")
def test_damaged_frames_share_one_deferral_and_are_counted_once_when_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    _corpus(tmp_path, 24)
    damaged = (3, 4, 17)
    reads = _FlakyReads(monkeypatch, {second: _mismatches(99) for second in damaged})
    renderer = _renderer(tmp_path, _job(24, 12))
    rejects = metrics.REJECTS.labels("skycam_east", "changed")
    outputs = [metrics.FRAMES.labels("skycam_east", r) for r in ("rendered", "gap")]
    lost, rejected = _lost(), rejects._value.get()
    frames = sum(c._value.get() for c in outputs)
    with pytest.raises(FrameDeferred):
        renderer.advance(FAR_FUTURE)
    # A final verdict in a block that then fails to commit is not counted either.
    with monkeypatch.context() as patch:
        patch.setattr(render_module, "validate_block", _raise_io_error)
        with pytest.raises(OSError):
            renderer.advance(FAR_FUTURE)
    assert (_lost(), rejects._value.get()) == (lost, rejected)
    assert sum(c._value.get() for c in outputs) == frames
    assert renderer.advance(FAR_FUTURE) == 1 and renderer.complete
    verdicts = _verdicts(renderer)
    assert [s for s, verdict in enumerate(verdicts) if verdict == "changed"] == list(damaged)
    assert (_lost(), rejects._value.get()) == (lost + 3, rejected + 3)
    assert sum(c._value.get() for c in outputs) == frames + 12
    assert all(reads.reads.count(second) == 6 for second in damaged)  # two in each pass


def _raise_io_error(*_: object) -> None:
    raise OSError(5, "Input/output error")


@pytest.mark.usefixtures("plain_decode")
@pytest.mark.parametrize("failed_reads", [1, 2, 99])
def test_a_tail_frame_is_read_again_before_its_slot_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_reads: int
) -> None:
    # Slot 19, just before b = 20, was captured 0.2 s after b: only the tail judges it.
    late = synthetic.Frame(
        int(T0.timestamp() + 19) * NS,
        synthetic.jpeg(synthetic.sky(W, H, 9)),
        offset_ns=1_200_000_000,
    )
    synthetic.write_chunks(
        tmp_path, "skycam_east", [*_frames_at(T0, range(19)), late], geometry=(W, H)
    )
    _FlakyReads(monkeypatch, {19: _mismatches(failed_reads)})
    renderer = _renderer(tmp_path, _job(20, 10))
    lost = _lost()
    if failed_reads > 1:
        with pytest.raises(FrameDeferred):
            renderer.advance(FAR_FUTURE)
        assert renderer.metas == [] and _lost() == lost
    assert renderer.advance(FAR_FUTURE) == 1 and renderer.complete
    final = failed_reads == 99
    assert _verdicts(renderer) == ["ok"] * 19 + ["changed" if final else "ok"]
    assert _lost() == lost + int(final)


@pytest.mark.usefixtures("plain_decode")
def test_an_io_error_on_a_tail_frame_defers_the_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    late = synthetic.Frame(
        int(T0.timestamp() + 19) * NS,
        synthetic.jpeg(synthetic.sky(W, H, 9)),
        offset_ns=1_200_000_000,
    )
    synthetic.write_chunks(
        tmp_path, "skycam_east", [*_frames_at(T0, range(19)), late], geometry=(W, H)
    )
    errors: list[Exception] = [OSError(5, "Input/output error") for _ in range(3)]
    _FlakyReads(monkeypatch, {19: errors})
    renderer = _renderer(tmp_path, _job(20, 10))
    for _ in range(3):
        with pytest.raises(OSError):
            renderer.advance(FAR_FUTURE)
        assert renderer.metas == []
    assert renderer.advance(FAR_FUTURE) == 1
    assert _verdicts(renderer) == ["ok"] * 20


def test_a_failed_pass_is_remembered_per_product_however_old_the_frame_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _corpus(tmp_path, 2)
    _FlakyReads(monkeypatch, {1: _mismatches(99)})
    index = ChunkIndex(tmp_path, _expected())
    start = instant("2026-10-23T15:00:00Z")
    index.refresh(start, start + 60)
    frame = index.window(start, start + 60).frames[1]
    with pytest.raises(FrameDeferred):
        index.read_frame(frame, "film")
    # The hourly choice is another decision: it gets passes of its own.
    with pytest.raises(FrameDeferred):
        index.read_frame(frame, "still")
    # The chunk leaves memory while its segment or slot backs off; the failed pass stays known.
    index.prune(start + 60 * 86400)
    assert not index.chunks
    for product in ("film", "still"):
        with pytest.raises(IntakeError):
            index.read_frame(frame, product)


@pytest.mark.usefixtures("plain_decode")
def test_losses_are_counted_even_when_the_clean_up_after_the_commit_point_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import render as render_module

    _corpus(tmp_path, 24)
    _FlakyReads(monkeypatch, {5: _mismatches(99)})
    renderer = _renderer(tmp_path, _job(24, 12))
    lost = _lost()
    with pytest.raises(FrameDeferred):
        renderer.advance(FAR_FUTURE)
    link = os.link

    def link_then_fail(source: Path, target: Path) -> None:
        link(source, target)
        monkeypatch.setattr(render_module, "fsync_dir", _raise_io_error)

    fsync_dir = render_module.fsync_dir

    monkeypatch.setattr(render_module.os, "link", link_then_fail)
    with pytest.raises(OSError):
        renderer.advance(FAR_FUTURE)
    monkeypatch.setattr(render_module, "fsync_dir", fsync_dir)
    assert _renderer(tmp_path, renderer.job).complete  # durable: a restart counts nothing
    assert _lost() == lost + 1


def test_deferrals_in_different_blocks_never_add_up_to_a_long_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline.worker import LOOP_SECONDS, PipelineConfig, Worker

    now = _at("2026-10-23T15:00:00+00:00")
    row = schedule.SegmentRow(id=uuid.uuid4(), state="processing", job=_job(7200, 600))

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return [row]

    # Every block defers once and then renders.
    outcomes = [outcome for _ in range(10) for outcome in (FrameDeferred(), 1, 0)]

    def advance(*_: object, **__: object) -> int:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(schedule, "active", active)
    monkeypatch.setattr(SegmentRenderer, "advance", advance)
    config = PipelineConfig("skycam_east", tmp_path, _expected(), Recipe())
    worker = Worker(config, None, None, None)  # type: ignore[arg-type]
    for _ in range(10):
        asyncio.run(worker.step(now))
        assert worker.backoff[row.id] == (1, now + timedelta(seconds=LOOP_SECONDS))
        now += timedelta(seconds=LOOP_SECONDS)
        asyncio.run(worker.step(now))
        assert row.id not in worker.backoff
    assert not outcomes


@needs_ffmpeg
def test_each_block_records_the_build_that_rendered_it(tmp_path: Path) -> None:
    _corpus(tmp_path, 240)
    job = _job(240, 120)

    class Killed(Exception):
        pass

    def kill(last: int) -> None:
        raise Killed

    old = Recipe(encoder="ffmpeg version 9.0.1", image="sha256:" + "1" * 64)
    with pytest.raises(Killed):
        _renderer(tmp_path, job, recipe=old, after_block=kill).advance(FAR_FUTURE)
    new = Recipe(encoder="ffmpeg version 9.0.2", image="sha256:" + "2" * 64)
    resumed = _renderer(tmp_path, job, recipe=new)
    assert resumed.rendered == 60
    resumed.advance(FAR_FUTURE)
    builds = prepare(resumed, weather=None, expected_revision=0).result.mezzanine_builds
    assert [(b.image[-1], b.first, b.last) for b in builds] == [("1", 0, 60), ("2", 60, 120)]


CADENCES = pytest.mark.parametrize("cadence_ms", [1000, 2000], ids=["1Hz", "0.5Hz"])


@CADENCES
def test_release_point_never_drops_a_frame_the_next_block_reads(
    tmp_path: Path, cadence_ms: int
) -> None:
    start = _at("2026-10-23T10:00:00+00:00")
    expected = _expected(cadence_ms=cadence_ms)
    step = cadence_ms // 1000
    # Captures trailing their slot by up to the whole lag budget: half a period late + 5 s.
    worst = int((expected.max_lag - Fraction(1, 10)) * NS)
    frames = [
        synthetic.Frame(
            int(start.timestamp() + s) * NS,
            synthetic.jpeg(synthetic.sky(W, H, 1)),
            offset_ns=offset,
        )
        for s, offset in zip(
            range(0, 600, step), [100_000_000, worst // 2, worst] * 300, strict=False
        )
    ]
    synthetic.write_chunks(tmp_path, "skycam_east", frames, geometry=(W, H), cadence_ms=cadence_ms)
    job = SegmentJob(
        "skycam_east", date(2026, 10, 23), "daytime", 1, start, start + timedelta(seconds=600), 50
    )
    renderer = _renderer(tmp_path, job, cadence_ms=cadence_ms)
    assert renderer.released_through() is None
    renderer.metas = [{"first": 0, "last": 20}]
    through = renderer.released_through()
    assert through is not None
    first, last = renderer.next_block() or (0, 0)
    g = renderer.geometry
    owned = g.owned(first, last)
    lo = max(g.start, min(g.shutter(first)[0], owned[0]) - 2 * expected.interval)
    hi = min(g.end, max(g.shutter(last - 1)[1], owned[1]) + 2 * expected.interval)
    renderer.index.refresh(lo, hi)
    read = renderer.index.window(lo, hi).frames
    assert read and min(c.slot for c in read) >= through
    assert through == lo - expected.max_lag == lo - (Fraction(cadence_ms, 2000) + 5)
    # The slot of the most-delayed frame the next block reads is still kept.
    assert any(c.time - c.slot > expected.max_lag - 1 for c in read)
    renderer.metas = [{"first": 0, "last": 50}]
    assert renderer.released_through() == g.end


def test_slow_grid_and_default_cadence() -> None:
    from weather.pipeline.worker import PipelineConfig

    start = instant("2026-10-23T10:00:00Z")
    grid = Expected("skycam_west", 2000, 333, W, H).grid(start, start + 60)
    assert len(grid) == 30 and grid[0] == start + F("0.333")
    assert all((key - F("0.333")) % 2 == 0 for key in grid)
    config = PipelineConfig.from_environment("skycam_west", {})
    assert (config.expected.cadence_ms, config.expected.phase_ms) == (2000, 333)
    assert config.expected.max_lag == 6


def test_mezzanine_hash_check_is_paced_to_its_read_cap(tmp_path: Path) -> None:
    import hashlib

    data = bytes(range(256)) * (4 * 4096 + 17)  # just over 4 MiB: five 1 MiB reads
    path = tmp_path / "block.mkv"
    path.write_bytes(data)
    now = [100.0]
    sleeps: list[float] = []
    reads: list[tuple[int, float]] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    rate = 2 * (1 << 20)  # 2 MiB/s: each 1 MiB read must end 0.5 s after the previous one
    digest = file_sha256(
        path,
        bytes_per_second=rate,
        clock=lambda: now[0],
        sleep=sleep,
        on_read=lambda size, slept: reads.append((size, slept)),
    )
    assert digest == hashlib.sha256(data).hexdigest()
    assert sum(size for size, _ in reads) == len(data)
    # The clock only moves while sleeping, so the mean rate from the first byte is exactly the cap.
    assert now[0] - 100.0 == pytest.approx(len(data) / rate)
    assert [slept for _, slept in reads] == pytest.approx(sleeps)
    # Unpaced: the same digest and no wait.
    sleeps.clear()
    assert file_sha256(path, sleep=sleep) == digest and sleeps == []


def test_verify_read_cap_configuration() -> None:
    from weather.pipeline.worker import PipelineConfig

    config = PipelineConfig.from_environment("skycam_west", {})
    assert (config.verify_read_mibps, config.verify_budget_minutes) == (16, 45)
    env = {
        "WEATHER_PIPELINE_VERIFY_READ_MIBPS": "0",
        "WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES": "30",
    }
    config = PipelineConfig.from_environment("skycam_west", env)
    assert (config.verify_read_mibps, config.verify_budget_minutes) == (0, 30)
    for name, bad in (
        ("WEATHER_PIPELINE_VERIFY_READ_MIBPS", "-1"),
        ("WEATHER_PIPELINE_VERIFY_READ_MIBPS", "1025"),
        ("WEATHER_PIPELINE_VERIFY_READ_MIBPS", "fast"),
        ("WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES", "5"),
        ("WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES", "91"),
    ):
        with pytest.raises(ValueError):
            PipelineConfig.from_environment("skycam_west", {name: bad})


def test_verify_rate_holds_the_cap_until_the_budget_needs_more() -> None:
    from weather.pipeline.finalize import verify_rate

    cap, ceiling = 16 * (1 << 20), 23 * (1 << 20)
    # A December skycam check (25 GB, 40 min left) stays at the cap.
    assert verify_rate(cap, 25 * 10**9, 2400, ceiling) == cap
    # A 45 GB check with 40 min left needs 18.75 MB/s: raised just enough.
    assert verify_rate(cap, 45 * 10**9, 2400, ceiling) == pytest.approx(45 * 10**9 / 2400)
    # Late after a restart, or past its budget: the ceiling, never unpaced.
    assert verify_rate(cap, 45 * 10**9, 60, ceiling) == ceiling
    assert verify_rate(cap, 45 * 10**9, 0, ceiling) == ceiling
    assert verify_rate(cap, 1, -5, ceiling) == ceiling
    # An ordinary cap above the ceiling is kept; without a ceiling the cap is never raised.
    assert verify_rate(cap, 45 * 10**9, 60, 1.0) == cap
    assert verify_rate(cap, 45 * 10**9, 60) == cap
    # No cap: unpaced; no budget: the cap alone.
    assert verify_rate(None, 45 * 10**9, 2400, ceiling) is None
    assert verify_rate(cap, 45 * 10**9, None, ceiling) == cap


@pytest.mark.parametrize("late_minutes", [0, 57, 76], ids=["on_time", "restart", "past_budget"])
def test_concurrent_verify_reads_stay_in_the_total_and_meet_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_minutes: int
) -> None:
    """Three cameras start their finalize read together, on time or late after a release. Bytes
    are scaled down; the clock moves only in the pacing, so storage and encoder are infinitely
    fast and pacing alone must hold the total, also after a stall that all three share."""
    from weather.pipeline import finalize, render
    from weather.pipeline.finalize import HashedBlocks, verify_rate
    from weather.pipeline.worker import VERIFY_CEILING_MIBPS

    scale, count, mib = 10_000, 52, 1 << 20
    monkeypatch.setattr(render, "HASH_CHUNK", 1024)
    monkeypatch.setattr(finalize, "HASH_CHUNK", 1024)
    # The largest December daytime segments, and the deployed read cap and budget.
    sizes = {
        "skycam_east": 29_300_000_000,
        "skycam_west": 27_500_000_000,
        "frontyard_1": 50_300_000_000,
    }
    assert set(sizes) == set(VERIFY_CEILING_MIBPS)
    cap, budget, tail, deadline = 8 * mib, 75 * 60, 6 * 60, 120 * 60
    reads: list[tuple[float, int]] = []
    for camera, size in sizes.items():
        folder = tmp_path / camera
        folder.mkdir()
        blocks, digests = _feed_blocks(folder, (size // scale // count,) * count)
        now = [late_minutes * 60.0]
        stall = [now[0] + 600]

        def sleep(seconds: float, now: list[float] = now) -> None:
            now[0] += seconds

        def rate(remaining: int, now: list[float] = now, camera: str = camera) -> float | None:
            full = verify_rate(
                cap, remaining * scale, budget - now[0], VERIFY_CEILING_MIBPS[camera] * mib
            )
            return None if full is None else full / scale

        def on_read(
            done: int, slept: float, now: list[float] = now, stall: list[float] = stall
        ) -> None:
            reads.append((now[0] - slept, done * scale))
            if now[0] >= stall[0]:  # the share answers nobody for 40 s
                now[0] += 40
                stall[0] = float("inf")

        source = HashedBlocks(
            blocks, digests, rate=rate, on_read=on_read, clock=lambda now=now: now[0], sleep=sleep
        )
        source.close()
        source.verdict()
        assert source.hashed == count  # every block is still hashed
        # The encode's end, validation and upload follow the read within `tail`.
        assert now[0] + tail <= deadline, camera
    reads.sort()
    assert sum(done for _, done in reads) == pytest.approx(sum(sizes.values()), rel=0.01)
    window = peak = first = 0
    for at, done in reads:
        window += done
        while reads[first][0] <= at - 300:
            window -= reads[first][1]
            first += 1
        peak = max(peak, window)
    assert peak / 300 <= 60e6
    if late_minutes:
        assert peak / 300 > 50e6  # the catch-up really used the ceilings


def test_pacer_makes_up_only_a_few_seconds_after_a_stall() -> None:
    from weather.pipeline.render import PACE_CREDIT_SECONDS, Pacer

    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    pacer = Pacer(10.0, lambda: now[0], sleep)
    assert pacer.wait(10) == pytest.approx(1.0)
    now[0] += 60  # a stall
    burst = 0
    while not pacer.wait(10):
        burst += 10
    assert burst <= 10 * PACE_CREDIT_SECONDS + 10
    assert pacer.wait(10) == pytest.approx(1.0)  # back at the rate
    assert Pacer(None, lambda: now[0], sleep).wait(10) == 0.0


@needs_ffmpeg
@CADENCES
def test_hour_straddling_segment_off_the_hour_renders_every_frame(
    tmp_path: Path, cadence_ms: int
) -> None:
    start = _at("2026-10-23T10:59:00+00:00")
    step = cadence_ms // 1000
    synthetic.write_chunks(
        tmp_path,
        "skycam_east",
        _frames_at(start, range(0, 120, step)),
        geometry=(W, H),
        cadence_ms=cadence_ms,
    )
    job = SegmentJob(
        "skycam_east", date(2026, 10, 23), "daytime", 1, start, start + timedelta(seconds=120), 10
    )
    # A realistic 12 s step; blocks of 3 straddle 11:00.
    renderer = _renderer(tmp_path, job, block=3, cadence_ms=cadence_ms)
    renderer.advance(FAR_FUTURE)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.slots.expected == 120 // step
    assert prepared.result.slots.accepted == 120 // step and prepared.result.exposure.gaps == []


@needs_ffmpeg
@CADENCES
def test_a_slot_before_b_captured_after_b_counts_for_its_own_segment(
    tmp_path: Path, cadence_ms: int
) -> None:
    step = cadence_ms // 1000
    last = 20 - step
    frames = _frames_at(T0, range(0, last, step)) + [
        synthetic.Frame(
            int(T0.timestamp() + last) * NS,
            synthetic.jpeg(synthetic.sky(W, H, 9)),
            offset_ns=(step * 1000 + 200) * 1_000_000,  # lands 0.2 s after b
        )
    ]
    synthetic.write_chunks(tmp_path, "skycam_east", frames, geometry=(W, H), cadence_ms=cadence_ms)
    renderer = _renderer(tmp_path, _job(20, 10), cadence_ms=cadence_ms)
    renderer.advance(FAR_FUTURE)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.slots.accepted == 20 // step and prepared.result.slots.missing == 0


@needs_ffmpeg
def test_half_hertz_coverage_one_missed_slot_is_one_gap_frame(tmp_path: Path) -> None:
    """At 0.5 Hz a capture supports +-1 s, so a 6 s shutter (12 s step, 180 degrees) that
    loses one slot keeps 4 s of 6: below 0.90, a slate at that frame's own PTS only."""
    seconds = [s for s in range(0, 240, 2) if s != 102]
    synthetic.write_chunks(
        tmp_path,
        "skycam_east",
        _frames_at(T0, seconds, offset_ns=0),
        geometry=(W, H),
        cadence_ms=2000,
    )
    renderer = _renderer(tmp_path, _job(240, 20), cadence_ms=2000)
    renderer.advance(FAR_FUTURE)
    frames = [f for meta in renderer.metas for f in meta["frames"]]
    assert len(frames) == 20
    # Frame 8's shutter is [99, 105): the capture at 102 supported [101, 103).
    assert [k for k, f in enumerate(frames) if f["slate"]] == [8]
    assert frames[8]["coverage"] == round(4 / 6, 6)
    assert all(f["coverage"] == 1.0 for k, f in enumerate(frames) if k != 8)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert (prepared.result.slots.expected, prepared.result.slots.accepted) == (120, 119)
    assert prepared.result.exposure.gaps == [(8, 9)]
    # #144: the mezzanine keeps its slate, but the renditions fill it from frames 7 and 9.
    assert prepared.result.exposure.fill == gapfill.FILL
    assert [(r.first, r.last, r.mode) for r in prepared.result.exposure.filled] == [
        (8, 9, "interpolated")
    ]
    assert prepared.sidecar["coverage"]["exposure"]["filled"] == [
        {"first": 8, "last": 9, "mode": "interpolated"}
    ]
    native = next(r for r in prepared.result.renditions if r.role == "native")
    path = renderer.directory / "out" / "native.mp4"

    def mean(index: int) -> float:
        raw = ffmpeg.extract_frame(path, index, native.width, native.height)
        return float(np.frombuffer(raw, dtype=np.uint8).mean())

    before, filled, after = mean(7), mean(8), mean(9)
    assert abs(filled - (before + after) / 2) < 3
    assert abs(filled - SLATE_RGB[0]) > 10


@needs_ffmpeg
def test_v2_renders_a_frame_that_lost_one_slot_instead_of_a_gap(tmp_path: Path) -> None:
    """#144: under observed-exposure/v2 the 4/6-covered frame is a real exposure, not a slate."""
    seconds = [s for s in range(0, 240, 2) if s != 102]
    synthetic.write_chunks(
        tmp_path,
        "skycam_east",
        _frames_at(T0, seconds, offset_ns=0),
        geometry=(W, H),
        cadence_ms=2000,
    )
    renderer = _renderer(tmp_path, _job(240, 20), cadence_ms=2000, recipe=Recipe())
    renderer.advance(FAR_FUTURE)
    frames = [f for meta in renderer.metas for f in meta["frames"]]
    assert not any(f["slate"] for f in frames)
    assert frames[8]["coverage"] == round(4 / 6, 6)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.exposure.gaps == []
    assert prepared.result.recipe["recipe"] == "observed-exposure/v2"


@pytest.mark.parametrize("finally_invalid", [False, True])
def test_validation_retry_survives_io_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, finally_invalid: bool
) -> None:
    from weather.pipeline import intake as intake_module

    (path,) = synthetic.write_chunks(
        tmp_path, "skycam_east", _frames(range(2)), geometry=(W, H)
    )
    index = ChunkIndex(tmp_path, _expected())
    start = instant("2026-10-23T15:00:00Z")
    real = intake_module.parse_chunk
    errors = [ValueError("Invalid TAR"), OSError(5, "Input/output error")]
    if finally_invalid:
        errors.append(ValueError("Invalid TAR"))
    counter = metrics.INVALID_CHUNKS.labels("skycam_east")
    before = counter._value.get()

    def flaky(path: Path, expected: Expected) -> object:
        if errors:
            raise errors.pop(0)
        return real(path, expected)

    monkeypatch.setattr(intake_module, "parse_chunk", flaky)
    for _ in range(2):
        index.refresh(start, start + 60)
        assert index.unreadable == {path}
        assert not index.invalid
        assert counter._value.get() == before
    for _ in range(3):
        index.refresh(start, start + 60)
        assert not index.unreadable
        assert not index.validation_pending
        assert len(index.window(start, start + 60).frames) == (0 if finally_invalid else 2)
        assert counter._value.get() == before + int(finally_invalid)
    # A successful retry clears the failure even if pruning later requires a fresh parse.
    if not finally_invalid:
        index.prune(start + 120)
        errors.append(ValueError("Invalid TAR"))
        index.refresh(start, start + 60)
        assert index.unreadable == {path} and not index.invalid
        assert counter._value.get() == before


def test_invalid_chunk_metric_starts_at_zero_for_each_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prometheus_client import CollectorRegistry, Counter
    from weather.pipeline.recipe import CAMERAS

    registry = CollectorRegistry()
    counter = Counter(
        "weather_pipeline_invalid_chunks_total", "Test", ["camera"], registry=registry
    )
    monkeypatch.setattr(metrics, "INVALID_CHUNKS", counter)
    for camera in CAMERAS:
        metrics.zero_pipeline(camera)
        assert registry.get_sample_value(
            "weather_pipeline_invalid_chunks_total", {"camera": camera}
        ) == 0


@needs_ffmpeg
@pytest.mark.parametrize("error", [OSError(5, "Input/output error"), ValueError("Invalid TAR")])
def test_an_unreadable_chunk_defers_the_block_instead_of_rendering_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    from weather.pipeline import intake as intake_module

    _corpus(tmp_path, 120)
    renderer = _renderer(tmp_path, _job(120, 60))
    real = intake_module.parse_chunk
    state = {"failed": False}

    def flaky(path: Path, expected: Expected) -> object:
        if not state["failed"]:
            state["failed"] = True
            raise error
        return real(path, expected)

    monkeypatch.setattr(intake_module, "parse_chunk", flaky)
    with pytest.raises(OSError):
        renderer.advance(FAR_FUTURE)
    assert renderer.metas == []
    renderer.advance(FAR_FUTURE)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.slots.accepted == 120


@needs_ffmpeg
def test_an_invalid_chunk_is_rejected_once_after_retry_and_does_not_block_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import intake as intake_module

    _corpus(tmp_path, 120)
    renderer = _renderer(tmp_path, _job(120, 60))
    real = intake_module.parse_chunk
    bad = sorted((tmp_path / "sealed" / "skycam_east").rglob("*.tar"))[0]
    attempts = 0
    counter = metrics.INVALID_CHUNKS.labels("skycam_east")
    before = counter._value.get()

    def invalid(path: Path, expected: Expected) -> object:
        nonlocal attempts
        if path == bad:
            attempts += 1
            raise ValueError("Invalid TAR")
        return real(path, expected)

    monkeypatch.setattr(intake_module, "parse_chunk", invalid)
    with pytest.raises(OSError):
        renderer.advance(FAR_FUTURE)
    assert renderer.metas == []
    assert attempts == 1 and counter._value.get() == before
    renderer.advance(FAR_FUTURE)
    prepared = prepare(renderer, weather=None, expected_revision=0)
    assert prepared.result.slots.accepted == 60
    for _ in range(3):
        renderer.index.refresh(renderer.geometry.start, renderer.geometry.end)
    assert attempts == 2
    assert renderer.index.invalid == {bad}
    assert not renderer.index.unreadable
    assert not renderer.index.validation_pending
    assert counter._value.get() == before + 1


@needs_ffmpeg
def test_a_tail_attempt_never_downgrades_an_accepted_slot(tmp_path: Path) -> None:
    # Slot 19 (just before b = 20): one writer's capture landed at 19.1 and decodes; another
    # writer's attempt for the same slot landed after b and is corrupt.
    synthetic.write_chunks(tmp_path, "skycam_east", _frames_at(T0, range(20)), geometry=(W, H))
    corrupt = synthetic.corrupt_entropy(synthetic.jpeg(synthetic.sky(W, H, 3)))
    late = synthetic.Frame(int(T0.timestamp() + 19) * NS, corrupt, offset_ns=1_300_000_000)
    synthetic.write_chunks(tmp_path, "skycam_east", [late], geometry=(W, H), pod="second")
    renderer = _renderer(tmp_path, _job(20, 10))
    renderer.advance(FAR_FUTURE)
    verdicts = {k: v for meta in renderer.metas for k, v in meta["slots"].items()}
    from weather.pipeline.render import micros

    assert verdicts[micros(instant("2026-10-23T15:00:19Z"))] == "ok"
    assert prepare(renderer, weather=None, expected_revision=0).result.slots.accepted == 20


def test_header_only_chunk_reads_skip_frame_hashes_but_keep_the_binding(tmp_path: Path) -> None:
    """#146: the index reads headers and the manifest; frame SHA-256 is left to read_frame."""
    from weather.capture.chunks import read_chunk

    (path,) = synthetic.write_chunks(tmp_path, "skycam_east", _frames(range(0, 2)), geometry=(W, H))
    data = bytearray(path.read_bytes())
    data[1024] ^= 0xFF  # a frame body byte: hash differs, structure intact
    path.write_bytes(bytes(data))
    with pytest.raises(ValueError):
        read_chunk(path)
    records = read_chunk(path, hash_frames=False)
    assert records[0]["record_type"] == "chunk_header"
    # A manifest that disagrees with a member's length is still refused without hashing.
    text = path.read_bytes()
    marker = b'"bytes":'
    at = text.index(marker) + len(marker)
    end = at
    while text[end : end + 1].isdigit():
        end += 1
    wrong = text[:at] + str(int(text[at:end]) + 1).encode().rjust(end - at, b"0")[-(end - at) :]
    path.write_bytes(wrong + text[end:])
    with pytest.raises(ValueError):
        read_chunk(path, hash_frames=False)


def _small_block(path: Path, frames: int) -> None:
    encoder = ffmpeg.BlockEncoder(path, 64, 32)
    for k in range(frames):
        encoder.write(bytes([(k * 37) % 256, 90, 160]) * (64 * 32))
    encoder.close()


@needs_ffmpeg
def test_damaged_frame_names_the_first_frame_that_does_not_decode(tmp_path: Path) -> None:
    block = tmp_path / "00000.mkv"
    _small_block(block, 10)
    assert ffmpeg.damaged_frame(block, 10) is None
    ffmpeg.validate_block(block, 10)
    # A short block reports the frames it still has; validate_block keeps rejecting it.
    assert ffmpeg.damaged_frame(block, 11) == 10
    truncated = tmp_path / "00010.mkv"
    data = block.read_bytes()
    truncated.write_bytes(data[: len(data) // 2])
    index = ffmpeg.damaged_frame(truncated, 10)
    assert index is not None and 0 <= index < 10
    with pytest.raises(ffmpeg.FFmpegError, match="block_decode"):
        ffmpeg.validate_block(truncated, 10)


@needs_ffmpeg
def test_damaged_blocks_reports_segment_frames_once_per_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import finalize as finalize_module

    good, bad = tmp_path / "00000.mkv", tmp_path / "00010.mkv"
    _small_block(good, 10)
    _small_block(bad, 10)
    bad.write_bytes(bad.read_bytes()[: bad.stat().st_size // 2])
    metas = [
        {"first": 0, "last": 10, "mkv_sha256": "a"},
        {"first": 10, "last": 20, "mkv_sha256": "b"},
    ]
    damaged = finalize_module.damaged_blocks(metas, [good, bad])
    assert len(damaged) == 1 and damaged[0][0] == 10 and 10 <= damaged[0][1] < 20
    calls: list[tuple[Path, int]] = []

    def counting(path: Path, frames: int) -> int | None:
        calls.append((path, frames))
        return None

    monkeypatch.setattr(finalize_module, "damaged_frame", counting)
    assert finalize_module.damaged_blocks(metas, [good, bad]) == damaged
    assert calls == []  # cached per (block, recorded sha256)


# Finalize reads the mezzanine once: each block is hashed as it is fed to FFmpeg. A stand-in
# consumer (a Python child that reads the `pipe:<fd>` entries of the listing like FFmpeg's
# concat demuxer, one after another) exercises the feed without FFmpeg.
_CONSUMER = r"""
import os, sys
limit = int(sys.argv[2])
entries = [l.split("'")[1] for l in open(sys.argv[1]) if l.startswith("file ")]
out = sys.stdout.buffer
for number, entry in enumerate(entries):
    if number >= limit:
        break
    fd = int(entry.split(":")[1])
    while data := os.read(fd, 1 << 16):
        out.write(data)
out.flush()
"""


def _feed_blocks(tmp_path: Path, sizes: tuple[int, ...]) -> tuple[list[Path], list[str]]:
    blocks, digests = [], []
    for index, size in enumerate(sizes):
        path = tmp_path / f"{index * 60:05d}.mkv"
        path.write_bytes(bytes((index * 31 + k) % 251 for k in range(size)))
        blocks.append(path)
        digests.append(hashlib.sha256(path.read_bytes()).hexdigest())
    return blocks, digests


def _consume(source: object, limit: int = 1 << 30) -> bytes:
    from weather.pipeline.finalize import HashedBlocks

    assert isinstance(source, HashedBlocks)
    import sys

    process = subprocess.Popen(
        [sys.executable, "-c", _CONSUMER, str(source.listing), str(limit)],
        stdout=subprocess.PIPE,
        pass_fds=source.fds,
    )
    source.start(process)  # type: ignore[arg-type]
    output, _ = process.communicate(timeout=60)
    source.close()
    return output


def test_finalize_hashes_each_block_as_it_feeds_it_and_accepts_matching_blocks(
    tmp_path: Path,
) -> None:
    from weather.pipeline.finalize import HashedBlocks

    blocks, digests = _feed_blocks(tmp_path, (3 << 20, 5, 1 << 20, 70_000))
    reads: list[int] = []
    source = HashedBlocks(blocks, digests, on_read=lambda size, _: reads.append(size))
    listing = source.listing
    assert listing.parent != tmp_path  # pipe numbers stay off the staging share
    output = _consume(source)
    assert output == b"".join(block.read_bytes() for block in blocks)
    source.verdict()
    # Every byte was read from staging exactly once.
    assert sum(reads) == sum(block.stat().st_size for block in blocks)
    assert source.hashed == len(blocks) and source.changed is None
    assert not listing.exists()


def test_finalize_feed_stops_and_discards_outputs_when_a_block_hash_differs(
    tmp_path: Path,
) -> None:
    from weather.pipeline.finalize import BlocksChanged, HashedBlocks

    blocks, digests = _feed_blocks(tmp_path, (1 << 20, 1 << 20, 1 << 20))
    digests[1] = "0" * 64  # the record no longer matches the bytes on the share
    partial = tmp_path / ".tmp-native.mp4"
    partial.write_bytes(b"encoded from changed bytes")
    source = HashedBlocks(blocks, digests)
    output = _consume(source)
    # The feed stopped at the changed block: nothing after it reached the encoder.
    assert len(output) <= 2 << 20
    assert source.changed == 1
    with pytest.raises(BlocksChanged):
        source.verdict(discard=[partial])
    assert not partial.exists()


def test_finalize_feed_still_hashes_blocks_the_encoder_did_not_read(tmp_path: Path) -> None:
    from weather.pipeline.finalize import BlocksChanged, HashedBlocks

    blocks, digests = _feed_blocks(tmp_path, (1 << 20, 1 << 20, 1 << 20))
    # The consumer stops after one block (an encoder that failed early): the rest is hashed.
    source = HashedBlocks(blocks, digests)
    assert len(_consume(source, limit=1)) == 1 << 20
    source.verdict()
    assert source.hashed == 3
    digests[2] = "f" * 64
    source = HashedBlocks(blocks, digests)
    _consume(source, limit=1)
    with pytest.raises(BlocksChanged):
        source.verdict()
    # An aborted feed (its encoder was killed) is finished by the verdict itself.
    source = HashedBlocks(blocks, digests)
    source.abort()
    _consume(source)
    assert source.hashed == 0
    with pytest.raises(BlocksChanged):
        source.verdict()
    assert source.changed == 2


def test_finalize_feed_is_paced_to_the_verify_read_cap(tmp_path: Path) -> None:
    from weather.pipeline.finalize import HashedBlocks

    blocks, digests = _feed_blocks(tmp_path, (2 << 20, 2 << 20))
    now = [100.0]
    sleeps: list[float] = []
    asked: list[int] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    def rate(remaining: int) -> float:
        asked.append(remaining)
        return 2 * (1 << 20)

    source = HashedBlocks(blocks, digests, rate=rate, clock=lambda: now[0], sleep=sleep)
    _consume(source)
    source.verdict()
    # The rate is asked per block with the bytes still to read, as for the former hash pass.
    assert asked == [4 << 20, 2 << 20]
    assert now[0] - 100.0 == pytest.approx(2.0)  # 4 MiB at 2 MiB/s
    assert sum(sleeps) == pytest.approx(2.0)


@needs_ffmpeg
@pytest.mark.parametrize("skip", [range(0), range(150, 152)], ids=["no_gaps", "gaps"])
def test_finalize_with_a_changed_block_publishes_nothing(tmp_path: Path, skip: range) -> None:
    from weather.pipeline.finalize import BlocksChanged

    _corpus(tmp_path, 240, skip=skip)
    renderer = _renderer(tmp_path, _job(240, 120))
    renderer.advance(FAR_FUTURE)
    good = [meta["mkv_sha256"] for meta in renderer.metas]
    renderer.metas[1]["mkv_sha256"] = "0" * 64
    with pytest.raises(BlocksChanged):
        prepare(renderer, weather=None, expected_revision=0)
    out = renderer.directory / "out"
    assert not (renderer.directory / RESULT).exists()
    assert not list(out.glob("*.mp4")) and not list(out.glob(".tmp-*"))
    # The same blocks with their true hashes finalize normally.
    for meta, digest in zip(renderer.metas, good, strict=True):
        meta["mkv_sha256"] = digest
    assert prepare(renderer, weather=None, expected_revision=0).result.frames == 120


def test_rendered_through_timestamp_never_goes_back() -> None:
    def value() -> float | None:
        return prometheus_client.REGISTRY.get_sample_value(
            "weather_pipeline_rendered_through_timestamp_seconds", {"camera": "through_test"}
        )

    assert value() is None  # absent until known, so a rule never sees an age since 1970
    for seconds, shown in ((100.0, 100.0), (40.0, 100.0), (160.0, 160.0)):
        metrics.rendered_through("through_test", seconds)
        assert value() == shown


@pytest.mark.usefixtures("raw_blocks")
@pytest.mark.parametrize("fault", ["sync", "link-answer"])
def test_a_block_that_was_linked_before_an_error_never_blocks_the_film(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from weather.pipeline import render as render_module
    from weather.pipeline.worker import PipelineConfig, Worker

    job = _job(24, 12)
    config = PipelineConfig("skycam_east", tmp_path, _expected(), Recipe())
    worker = Worker(config, None, None, None)  # type: ignore[arg-type]
    row = schedule.SegmentRow(id=uuid.uuid4(), state="rendering", job=job)
    renderer = _renderer(tmp_path, job, block=6)
    worker.renderers[row.id] = renderer
    link, sync = os.link, render_module.fsync_dir

    def failing_sync(path: Path) -> None:
        if (path / "00000.mkv").exists():
            raise OSError(errno.EIO, "one error")
        sync(path)

    def answerless_link(source: Path, target: Path) -> None:
        link(source, target)
        raise OSError(errno.EIO, "the link worked")

    with monkeypatch.context() as patch:
        if fault == "sync":
            patch.setattr(render_module, "fsync_dir", failing_sync)
        else:
            patch.setattr(render_module.os, "link", answerless_link)
        with pytest.raises(OSError, match="one error|the link worked") as error:
            renderer.advance(FAR_FUTURE, limit=1)
    stored = (renderer.blocks_dir / "00000.mkv").read_bytes()
    worker._failed(row, T0, "render", error.value)
    assert row.id not in worker.renderers
    again = _renderer(tmp_path, job, block=6)  # what the next loop makes
    assert again.rendered == 6
    assert again.advance(FAR_FUTURE) == 1 and again.complete
    assert (again.blocks_dir / "00000.mkv").read_bytes() == stored
    if fault == "sync":
        # Recorded with the link: the renderer that met the error does not refuse its own block.
        assert renderer.rendered == 6
