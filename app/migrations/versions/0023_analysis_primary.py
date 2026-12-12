# SPDX-License-Identifier: MIT
"""Allow primary vision without rewriting the route recorded for previous analyses."""

from alembic import op

revision = "0023_analysis_primary"
down_revision = "0022_staging_proof"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Replace the CHECK atomically. Old and new workers can publish during the rollout.
    op.execute("""
        ALTER TABLE weather.analysis_revision
        DROP CONSTRAINT ck_analysis_revision_identity,
        ADD CONSTRAINT ck_analysis_revision_identity CHECK (
          revision > 0 AND calls >= 0 AND evidence_count >= 0
          AND media_sha256 ~ '^[0-9a-f]{64}$' AND prompt_sha256 ~ '^[0-9a-f]{64}$'
          AND schema_sha256 ~ '^[0-9a-f]{64}$' AND evidence_hash ~ '^[0-9a-f]{64}$'
          AND author_kind IN ('model','operator')
          AND (author_kind <> 'model' OR (
            model_route IN ('llm.primary.longctx.mm', 'llm.primary.longctx')
            AND model ~ '^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$'
          ))
        )
    """)


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
