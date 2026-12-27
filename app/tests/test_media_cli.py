# SPDX-License-Identifier: MIT
import json
from unittest.mock import AsyncMock

import pytest
from weather.publish import cli
from weather.publish.model import MEDIA_BUCKET
from weather.scheduler.lifecycle import GcRefused, PurgeRefused


@pytest.mark.parametrize(("deleted", "errors"), [(2, 1), (0, 3)], ids=["partial", "all"])
def test_gc_errors_exit_nonzero_with_complete_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    deleted: int,
    errors: int,
) -> None:
    result = {
        "orphan_candidates": 2,
        "tombstone_candidates": 1,
        "deleted": deleted,
        "kept_after_audit": 0,
        "errors": errors,
    }
    lifecycle = AsyncMock(return_value=result)
    monkeypatch.setattr(cli, "_lifecycle", lifecycle)

    with pytest.raises(SystemExit) as raised:
        cli.main(["gc", "--bucket", MEDIA_BUCKET])

    assert raised.value.code == 2
    output = capsys.readouterr()
    assert json.loads(output.out) == result
    assert len(output.out.splitlines()) == 1
    assert "errors" in output.err
    lifecycle.assert_awaited_once()
    args = lifecycle.await_args.args[0]
    assert (args.command, args.bucket, args.dry_run) == ("gc", MEDIA_BUCKET, False)


@pytest.mark.parametrize("dry_run", [False, True], ids=["clean", "dry-run"])
def test_gc_without_errors_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    result = {
        "orphan_candidates": 2,
        "tombstone_candidates": 1,
        "deleted": 0 if dry_run else 2,
        "kept_after_audit": 0 if dry_run else 1,
        "errors": 0,
    }
    lifecycle = AsyncMock(return_value=result)
    monkeypatch.setattr(cli, "_lifecycle", lifecycle)

    cli.main(["gc", "--bucket", MEDIA_BUCKET] + (["--dry-run"] if dry_run else []))

    output = capsys.readouterr()
    assert json.loads(output.out) == result
    assert output.err == ""
    lifecycle.assert_awaited_once()
    args = lifecycle.await_args.args[0]
    assert (args.command, args.bucket, args.dry_run) == ("gc", MEDIA_BUCKET, dry_run)


@pytest.mark.parametrize("errors", [0, 2], ids=["clean", "errors"])
def test_reconcile_reports_complete_json_and_failure_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    errors: int,
) -> None:
    result = {
        "committed": 1,
        "orphaned": 2,
        "sidecars_restored": 3,
        "multipart_aborted": 4,
        "errors": errors,
    }
    reconcile = AsyncMock(return_value=result)
    monkeypatch.setattr(cli, "_reconcile", reconcile)

    if errors:
        with pytest.raises(SystemExit) as raised:
            cli.main(["reconcile"])
        assert raised.value.code == 2
    else:
        cli.main(["reconcile"])

    output = capsys.readouterr()
    assert json.loads(output.out) == result
    assert len(output.out.splitlines()) == 1
    if errors:
        assert "errors" in output.err
    else:
        assert output.err == ""
    reconcile.assert_awaited_once_with()


@pytest.mark.parametrize("dry_run", [False, True])
def test_expire_without_errors_field_succeeds(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
) -> None:
    result = {"candidates": {"video:video": 2}, "expired": 0 if dry_run else 2}
    lifecycle = AsyncMock(return_value=result)
    monkeypatch.setattr(cli, "_lifecycle", lifecycle)

    cli.main(["expire"] + (["--dry-run"] if dry_run else []))

    output = capsys.readouterr()
    assert json.loads(output.out) == result
    assert output.err == ""
    lifecycle.assert_awaited_once()
    args = lifecycle.await_args.args[0]
    assert (args.command, args.dry_run) == ("expire", dry_run)


@pytest.mark.parametrize(
    ("argv", "refusal", "message"),
    [
        (
            ["gc", "--bucket", MEDIA_BUCKET],
            GcRefused("grace_too_short"),
            "GC refused: grace_too_short\n",
        ),
        (
            [
                "purge",
                "00000000-0000-4000-8000-000000000001",
                "--bucket",
                MEDIA_BUCKET,
                "--reason",
                "test_removal",
                "--actor",
                "operator",
            ],
            PurgeRefused("not_withdrawn"),
            "Purge refused: not_withdrawn\n",
        ),
    ],
    ids=["gc", "purge"],
)
def test_lifecycle_refusal_keeps_distinct_exit_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    refusal: Exception,
    message: str,
) -> None:
    lifecycle = AsyncMock(side_effect=refusal)
    monkeypatch.setattr(cli, "_lifecycle", lifecycle)

    with pytest.raises(SystemExit) as raised:
        cli.main(argv)

    assert raised.value.code == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == message
    lifecycle.assert_awaited_once()
