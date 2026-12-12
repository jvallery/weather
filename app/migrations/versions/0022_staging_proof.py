# SPDX-License-Identifier: MIT
"""Add optional identity evidence for stale staging targets. Existing rows lack proof.

The original sha256 is exclusively a chunk manifest digest (0021). Neither existing rows
nor the behavior of clients that omit the new column changes.
"""

from alembic import op

revision = "0022_staging_proof"
down_revision = "0021_staging_orphan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE weather.staging_deletion ADD COLUMN stale_sha256 varchar(64),
        ADD CONSTRAINT ck_staging_deletion_proof CHECK (
            stale_sha256 IS NULL OR (
                class IN ('render','orphan') AND stale_sha256 ~ '^[0-9a-f]{64}$'
            )
        ) NOT VALID
    """)


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
