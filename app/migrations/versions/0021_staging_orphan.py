# SPDX-License-Identifier: MIT
"""`staging_deletion` gains the `orphan` class. Expand-only; inline DDL.

The stale sweeps of the staging cleanup delete files no catalog row can cover (a non-chunk file
in a sealed hour or tmp directory) and render directories whose segment row does not exist.
Neither has a chunk or a segment id, so they get their own class: `chunk_id`, `segment_id` and
`sha256` stay null, and the name is anchored to the row's own camera directory exactly as for
the other classes. An abandoned render directory of a known segment keeps the `render` class.
Widening both CHECKs only admits new rows; existing rows and running code are unaffected.
"""

from alembic import op

revision = "0021_staging_orphan"
down_revision = "0020_camera_output_grant"
branch_labels = None
depends_on = None

CAMERAS = "'skycam_east','skycam_west','frontyard_1'"
SHA256 = "'^[0-9a-f]{64}$'"
CHUNK_NAME = r"'/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z/[A-Za-z0-9_-]{1,120}[.]tar$'"
TMP_NAME = r"'/[0-9]{1,20}_[0-9]{1,20}__[A-Za-z0-9_-]{1,120}[.]tar$'"
RENDER_NAME = r"'/[0-9]{4}-[0-9]{2}-[0-9]{2}_(daytime|overnight)_r[0-9]{1,9}-[A-Za-z0-9._-]{1,80}$'"
# One path component that is never a dot file (cleanup.STRAY_NAME).
STRAY = r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,149}$"
ORPHAN_SEALED = f"'/[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}Z/{STRAY}'"
ORPHAN_TMP = f"'/{STRAY}'"


def statements() -> list[str]:
    return [
        "ALTER TABLE weather.staging_deletion DROP CONSTRAINT ck_staging_deletion_target",
        f"""ALTER TABLE weather.staging_deletion ADD CONSTRAINT ck_staging_deletion_target CHECK (
              class IN ('chunk','tmp','render','orphan')
              AND camera_id IN ({CAMERAS}) AND bytes >= 0 AND length(reason) > 0
              AND (class = 'chunk') = (chunk_id IS NOT NULL)
              AND (class = 'chunk') = (sha256 IS NOT NULL)
              AND (class = 'render') = (segment_id IS NOT NULL)
              AND (sha256 IS NULL OR sha256 ~ {SHA256})
              AND (unlinked_at IS NULL OR unlinked_at >= decided_at))""",
        "ALTER TABLE weather.staging_deletion DROP CONSTRAINT ck_staging_deletion_name",
        f"""ALTER TABLE weather.staging_deletion ADD CONSTRAINT ck_staging_deletion_name CHECK (
              (class = 'chunk' AND name ~ ('^sealed/' || camera_id || {CHUNK_NAME}))
              OR (class = 'tmp' AND name ~ ('^tmp/' || camera_id || {TMP_NAME}))
              OR (class = 'render' AND name ~ ('^render/' || camera_id || {RENDER_NAME}))
              OR (class = 'orphan' AND (
                name ~ ('^sealed/' || camera_id || {ORPHAN_SEALED})
                OR name ~ ('^tmp/' || camera_id || {ORPHAN_TMP})
                OR name ~ ('^render/' || camera_id || {RENDER_NAME}))))""",
    ]


def upgrade() -> None:
    for statement in statements():
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
