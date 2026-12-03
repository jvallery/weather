# SPDX-License-Identifier: MIT
"""Accept the immutable generation directory form alongside existing preview rows."""

from alembic import op

revision = "0019_preview_generation_paths"
down_revision = "0018_visible_asset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE weather.camera_preview
        DROP CONSTRAINT ck_camera_preview_path,
        ADD CONSTRAINT ck_camera_preview_path CHECK (
            path IN ('previews/' || camera_id || '/' || generation || '-' || variant || '.jpg',
                     'previews/' || camera_id || '/' || generation || '/' || variant || '.jpg')
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
