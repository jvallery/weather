# SPDX-License-Identifier: MIT
"""Install both sanitized derivatives together without overwriting a published generation."""

import errno
import os
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from weather.pipeline.render import fsync_dir

from . import policy
from .jpeg import VARIANTS

Derivative = tuple[str, bytes, int, int]
NAMES = {f"{variant}.jpg" for variant, _ in VARIANTS}
LEGACY = re.compile(r"(\d{1,16})-(?:large|small)\.jpg")
GENERATION = re.compile(r"\d{1,16}")
PENDING = re.compile(r"\.bundle-\d{1,16}-[a-f0-9]{32}")
FILE_GRACE = timedelta(minutes=5)


def _same_pair(directory: Path, derivatives: list[Derivative]) -> bool:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if set(os.listdir(fd)) != NAMES:
            return False
        for variant, data, _, _ in derivatives:
            source = os.open(
                f"{variant}.jpg", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
            )
            with os.fdopen(source, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size != len(data)
                    or handle.read(len(data) + 1) != data
                ):
                    return False
        return True
    finally:
        os.close(fd)


def install(directory: Path, generation: int, derivatives: list[Derivative]) -> bool:
    """Return true for a durable new pair or an identical pair left before catalog commit."""
    if len(derivatives) != 2 or {f"{variant}.jpg" for variant, *_ in derivatives} != NAMES:
        raise ValueError("Expected a complete sanitized preview pair")
    directory.mkdir(parents=True, exist_ok=True)
    pending = directory / f".bundle-{generation}-{uuid4().hex}"
    pending.mkdir(mode=0o750)
    target = directory / str(generation)
    try:
        for variant, data, _, _ in derivatives:
            with (pending / f"{variant}.jpg").open("xb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        fsync_dir(pending)
        try:
            # POSIX rename cannot replace a populated directory. Both names appear together.
            pending.rename(target)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            if not _same_pair(target, derivatives):
                return False
        fsync_dir(directory)
        return True
    finally:
        if pending.exists():
            for name in NAMES:
                (pending / name).unlink(missing_ok=True)
            pending.rmdir()


def _remove_pair(path: Path) -> None:
    # Never descend into nested or unrelated entries, including links.
    with os.scandir(path) as entries:
        files = list(entries)
    if any(entry.name not in NAMES or not entry.is_file(follow_symlinks=False) for entry in files):
        return
    for entry in files:
        Path(entry.path).unlink(missing_ok=True)
    path.rmdir()


def clean(directory: Path, now: datetime) -> None:
    """Expire only known layouts, using the catalog's clock, under the publication lock."""
    try:
        with os.scandir(directory) as entries:
            files = list(entries)
    except FileNotFoundError:
        return
    cutoff = (now - policy.RETENTION - FILE_GRACE).timestamp()
    tmp_cutoff = (now - FILE_GRACE).timestamp()
    for entry in files:
        name, path = entry.name, Path(entry.path)
        legacy = LEGACY.fullmatch(name)
        if legacy and int(legacy[1]) * 60 < cutoff and entry.is_file(follow_symlinks=False):
            path.unlink(missing_ok=True)
        elif GENERATION.fullmatch(name) and int(name) * 60 < cutoff:
            if entry.is_dir(follow_symlinks=False):
                _remove_pair(path)
        elif LEGACY.fullmatch(name.removeprefix(".tmp-")) and name.startswith(".tmp-"):
            if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < tmp_cutoff:
                path.unlink(missing_ok=True)
        elif PENDING.fullmatch(name) and entry.is_dir(follow_symlinks=False):
            if entry.stat().st_mtime < tmp_cutoff:
                _remove_pair(path)
