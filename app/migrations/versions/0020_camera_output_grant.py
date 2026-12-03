# SPDX-License-Identifier: MIT
"""Fence preview and hourly catalog writers per camera. Ordinary generation zero is implicit.

The worker can check its configured grant, never transfer it. A shared row lock lasts until
the catalog transaction ends. Handoff compares the previous grant while taking a conflicting
row lock. Unmodified clients carry no transaction tag and can only write at ordinary epoch zero.
"""

from alembic import op

revision = "0020_camera_output_grant"
down_revision = "0019_preview_generation_paths"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE weather.camera_output_grant (
            camera_id varchar(32) NOT NULL,
            owner varchar(8) NOT NULL,
            epoch bigint NOT NULL,
            CONSTRAINT pk_camera_output_grant PRIMARY KEY (camera_id),
            CONSTRAINT ck_camera_output_grant_identity CHECK (
                camera_id ~ '^[a-z][a-z0-9_]{0,31}$' AND owner IN ('ordinary','recovery')
                AND epoch >= 0 AND (epoch <> 0 OR owner = 'ordinary'))
        )
    """)
    # Existing workers may already hold product locks during the rolling upgrade. Give all
    # three active cameras their row before their first concurrent writer checks the grant.
    op.execute("""
        INSERT INTO weather.camera_output_grant (camera_id, owner, epoch)
        VALUES ('skycam_east','ordinary',0), ('skycam_west','ordinary',0),
               ('frontyard_1','ordinary',0)
    """)
    op.execute("""
        CREATE FUNCTION weather.require_camera_output(p_camera text) RETURNS void
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            granted weather.camera_output_grant;
            supplied text := nullif(current_setting('weather.camera_output_token', true), '');
        BEGIN
            SELECT * INTO granted FROM weather.camera_output_grant
              WHERE camera_id=p_camera FOR SHARE;
            IF NOT FOUND THEN
                INSERT INTO weather.camera_output_grant(camera_id, owner, epoch)
                  VALUES (p_camera, 'ordinary', 0) ON CONFLICT (camera_id) DO NOTHING;
                SELECT * INTO STRICT granted FROM weather.camera_output_grant
                  WHERE camera_id=p_camera FOR SHARE;
            END IF;
            IF coalesce(supplied, jsonb_build_array(p_camera, 'ordinary', 0)::text)
                IS DISTINCT FROM jsonb_build_array(p_camera, granted.owner, granted.epoch)::text
            THEN
                RAISE EXCEPTION 'Camera output grant has changed' USING ERRCODE='WX001';
            END IF;
        END $$;
    """)
    op.execute("""
        CREATE FUNCTION weather.bind_camera_output(p_camera text, p_owner text, p_epoch bigint)
        RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            PERFORM set_config('weather.camera_output_token',
                               jsonb_build_array(p_camera, p_owner, p_epoch)::text, true);
            PERFORM weather.require_camera_output(p_camera);
        END $$;
    """)
    op.execute("""
        CREATE FUNCTION weather.transfer_camera_output(
            p_camera text, p_expected_owner text, p_expected_epoch bigint, p_next_owner text)
        RETURNS bigint LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            next_epoch bigint;
        BEGIN
            INSERT INTO weather.camera_output_grant(camera_id, owner, epoch)
              VALUES (p_camera, 'ordinary', 0) ON CONFLICT (camera_id) DO NOTHING;
            UPDATE weather.camera_output_grant SET owner=p_next_owner, epoch=epoch+1
              WHERE camera_id=p_camera AND owner=p_expected_owner AND epoch=p_expected_epoch
              RETURNING epoch INTO next_epoch;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Camera output handoff precondition failed' USING ERRCODE='WX001';
            END IF;
            RETURN next_epoch;
        END $$;
    """)
    op.execute("""
        CREATE FUNCTION weather.fence_camera_output_row() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF TG_OP='DELETE' THEN
                PERFORM weather.require_camera_output(OLD.camera_id);
                RETURN OLD;
            END IF;
            PERFORM weather.require_camera_output(NEW.camera_id);
            RETURN NEW;
        END $$;
    """)
    for signature in (
        "require_camera_output(text)",
        "bind_camera_output(text,text,bigint)",
        "transfer_camera_output(text,text,bigint,text)",
        "fence_camera_output_row()",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION weather.{signature} FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION weather.bind_camera_output(text,text,bigint) TO weather_worker"
    )
    # A retry with identical already-published bytes only updates its intent. It must still
    # hold a grant; a stale writer must not acknowledge success by way of this shortcut.
    op.execute("""
        CREATE TRIGGER fence_camera_output_commit BEFORE UPDATE OF state ON weather.upload_intent
        FOR EACH ROW WHEN (NEW.product='still' AND NEW.state='committed' AND OLD.state='pending')
        EXECUTE FUNCTION weather.fence_camera_output_row()
    """)
    # The editor's privacy withdrawal, read access and the reconciler's orphan marking are
    # independent of producer ownership. These triggers cover the legacy writer's actual DML.
    for table, event, condition in (
        ("camera_preview", "INSERT OR DELETE", ""),
        ("archival_still", "INSERT OR UPDATE OF active", ""),
        ("upload_intent", "INSERT", "WHEN (NEW.product='still')"),
        ("publication", "INSERT", "WHEN (NEW.product='still')"),
    ):
        op.execute(
            f"CREATE TRIGGER fence_camera_output BEFORE {event} ON weather.{table} "
            f"FOR EACH ROW {condition} EXECUTE FUNCTION weather.fence_camera_output_row()"
        )


def downgrade() -> None:
    raise RuntimeError("Production downgrade is disabled; use expand/contract or PITR")
