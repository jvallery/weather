# SPDX-License-Identifier: MIT
"""Durable attempts for object PUTs, so an unanswered one blocks deletion. Expand-only."""

from alembic import op

revision = "0025_object_put"
down_revision = "0024_object_delete"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE weather.object_put (
            id uuid CONSTRAINT pk_object_put PRIMARY KEY DEFAULT gen_random_uuid(),
            bucket varchar(32) NOT NULL CONSTRAINT ck_object_put_bucket
                CHECK (bucket IN ('weather-media','weather-originals')),
            object_key varchar(96) NOT NULL CONSTRAINT ck_object_put_object_key CHECK (
                object_key ~ '^[a-z]+/[0-9a-f]{64}[.][a-z0-9]{1,8}$'),
            started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            completed_at timestamptz CONSTRAINT ck_object_put_completed_at
                CHECK (completed_at >= started_at),
            outcome varchar(16) CONSTRAINT ck_object_put_outcome
                CHECK (outcome IN ('acknowledged','refused','reviewed')),
            CONSTRAINT ck_object_put_settled
                CHECK ((completed_at IS NULL) = (outcome IS NULL))
        )
    """)
    # Not unique: concurrent writers of one key each need their own answer.
    op.execute("""
        CREATE INDEX ix_object_put_unresolved ON weather.object_put(object_key)
        WHERE completed_at IS NULL
    """)
    op.execute("GRANT SELECT,INSERT ON weather.object_put TO weather_worker")
    op.execute("GRANT UPDATE (completed_at,outcome) ON weather.object_put TO weather_worker")


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
