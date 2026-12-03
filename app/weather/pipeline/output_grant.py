# SPDX-License-Identifier: MIT
"""A camera producer's configured grant. Capture once when starting the process."""

import os
import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


@dataclass(frozen=True)
class CameraOutputGrant:
    camera: str
    owner: str
    epoch: int

    @classmethod
    def from_environment(cls, camera: str) -> CameraOutputGrant:
        owner = os.getenv("WEATHER_CAMERA_OUTPUT_OWNER")
        epoch = os.getenv("WEATHER_CAMERA_OUTPUT_EPOCH")
        if owner is None and epoch is None:
            return cls(camera, "ordinary", 0)
        if (
            owner is None
            or owner not in {"ordinary", "recovery"}
            or epoch is None
            or re.fullmatch(r"0|[1-9][0-9]{0,18}", epoch) is None
            or int(epoch) >= 2**63
            or (epoch == "0" and owner != "ordinary")
        ):
            raise ValueError("Invalid camera output owner and epoch")
        return cls(camera, owner, int(epoch))

    async def guard(self, connection: AsyncConnection) -> None:
        """Assert and hold this grant through the caller's catalog transaction."""
        await connection.execute(
            text("SELECT weather.bind_camera_output(:camera, :owner, :epoch)"),
            {"camera": self.camera, "owner": self.owner, "epoch": self.epoch},
        )
