# SPDX-License-Identifier: MIT
"""Durable fences and truthful attempt history for object DELETEs. Expand-only."""

from alembic import op

revision = "0024_object_delete"
down_revision = "0023_analysis_primary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE weather.object_delete (
            id uuid CONSTRAINT pk_object_delete PRIMARY KEY DEFAULT gen_random_uuid(),
            bucket varchar(32) NOT NULL CONSTRAINT ck_object_delete_bucket
                CHECK (bucket IN ('weather-media','weather-originals')),
            object_key varchar(96) NOT NULL CONSTRAINT ck_object_delete_object_key CHECK (
                object_key ~ '^[a-z]+/[0-9a-f]{64}[.][a-z0-9]{1,8}$'),
            action varchar(16) NOT NULL CONSTRAINT ck_object_delete_action
                CHECK (action IN ('gc_deleted','purged')),
            asset_id uuid CONSTRAINT fk_object_delete_asset_id_media_asset
                REFERENCES weather.media_asset(id) ON DELETE RESTRICT,
            reason varchar(64) NOT NULL CONSTRAINT ck_object_delete_reason
                CHECK (length(reason) > 0),
            actor varchar(64) NOT NULL CONSTRAINT ck_object_delete_actor
                CHECK (length(actor) > 0),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            completed_at timestamptz CONSTRAINT ck_object_delete_completed_at
                CHECK (completed_at >= started_at)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_object_delete_unresolved ON weather.object_delete(object_key)
        WHERE completed_at IS NULL
    """)
    op.execute("CREATE INDEX ix_object_delete_key ON weather.object_delete(object_key)")
    op.execute("GRANT SELECT,INSERT ON weather.object_delete TO weather_worker")
    op.execute("GRANT UPDATE (completed_at) ON weather.object_delete TO weather_worker")


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
