-- Optional PostgreSQL 16 role for daily protection after migration 009.
-- The operator creates dedicated wb_backup and wb_receipts logins and holds their credentials separately.
-- Run once as the table owner. Do not grant writes on the member tables to obtain locks.
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '10s';
CREATE VIEW public.wb_snapshot_guard AS
SELECT 1 AS reserved FROM public.active_bindings WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.admission WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.asset_checks WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.asset_dependencies WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.asset_notes WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.batches WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.collection WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.dataset_jobs WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.dispatch WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.evaluation_runs WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.evaluation_sets WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.instances WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.native_jobs WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.parts WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.preparations WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.project_members WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.protection_checks WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.recovery_state WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.run_inputs WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.runs WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.schema_version WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.trajectory_labels WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.transfers WHERE false
UNION ALL
SELECT 1 AS reserved FROM public.versions WHERE false;
REVOKE ALL ON public.wb_snapshot_guard FROM PUBLIC;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO wb_backup;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO wb_backup;
GRANT UPDATE ON public.wb_snapshot_guard TO wb_backup;

-- Neither login can both open and certify a copy. The operator fixes max_age_seconds
-- in advance. The operation includes the point name after a fresh 128-bit nonce.
CREATE FUNCTION public.wb_pin(op text, age_seconds bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF op IS NULL OR op !~ '^backup-[a-f0-9]{32}:[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$' THEN
        RAISE EXCEPTION 'invalid backup operation';
    END IF;
    UPDATE public.recovery_state SET operation=op, issue='copy'
    WHERE operation IS NULL AND hold IS NULL AND max_age_seconds=age_seconds;
    RETURN FOUND;
END;
$$;

-- The receipt login has no table access. A finish cannot select another point,
-- supply the check timestamp, or credit an unselected or reselected version.
CREATE FUNCTION public.wb_notice(op text, outcome text, captured timestamptz, selected jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    pinned text;
    previous timestamptz;
BEGIN
    SELECT substring(operation FROM 41),database_at INTO pinned,previous
    FROM public.recovery_state WHERE operation=op AND hold IS NULL FOR UPDATE;
    IF NOT FOUND OR pinned='' THEN
        RAISE EXCEPTION 'changed recovery operation';
    END IF;
    IF outcome IS NULL THEN
        IF selected IS NULL OR captured IS NULL OR NOT isfinite(captured)
            OR captured>clock_timestamp() OR captured<previous THEN
            RAISE EXCEPTION 'missing or invalid snapshot boundary';
        END IF;
    ELSIF outcome NOT IN ('mismatch','failed','capacity','abandoned') OR captured IS NOT NULL THEN
        RAISE EXCEPTION 'invalid backup failure';
    END IF;
    INSERT INTO public.protection_checks
    SELECT v.project,v.id,v.protection_epoch,v.sha256,pinned,clock_timestamp(),outcome
    FROM public.versions v
    WHERE v.protected AND v.state IN ('ready','hidden') AND
        (selected IS NULL OR EXISTS (
            SELECT FROM jsonb_to_recordset(selected)
                AS s(project text,id text,protection_epoch bigint,sha256 text)
            WHERE (s.project,s.id,s.protection_epoch,s.sha256)=
                  (v.project,v.id,v.protection_epoch,v.sha256)))
    ON CONFLICT(project,version_id) DO UPDATE SET epoch=excluded.epoch,
        sha256=excluded.sha256,point=excluded.point,checked_at=excluded.checked_at,
        reason=excluded.reason;
    UPDATE public.recovery_state SET database_at=coalesce(captured,database_at),
        issue=outcome,operation=CASE WHEN outcome IS NULL OR outcome='abandoned'
                                    THEN NULL ELSE operation END;
END;
$$;

CREATE FUNCTION public.wb_invalidate_point(source_id uuid, damaged text, outcome text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF damaged IS NULL OR outcome IS NULL OR outcome NOT IN ('mismatch','failed','capacity') THEN
        RAISE EXCEPTION 'invalid audit failure';
    END IF;
    UPDATE public.recovery_state SET issue=outcome,
        verified_point=CASE WHEN verified_point=damaged THEN NULL ELSE verified_point END
    WHERE origin=source_id AND operation IS NULL AND hold IS NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'database changed during audit';
    END IF;
    UPDATE public.protection_checks SET reason=outcome, checked_at=clock_timestamp()
    WHERE point=damaged;
END;
$$;
REVOKE ALL ON FUNCTION public.wb_pin(text,bigint),
    public.wb_notice(text,text,timestamptz,jsonb),
    public.wb_invalidate_point(uuid,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.wb_pin(text,bigint) TO wb_backup;
GRANT EXECUTE ON FUNCTION public.wb_notice(text,text,timestamptz,jsonb),
    public.wb_invalidate_point(uuid,text,text) TO wb_receipts;
COMMIT;
