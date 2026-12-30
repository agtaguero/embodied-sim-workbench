-- Optional PostgreSQL 16 role for daily protection after migration 009.
-- The operator creates a dedicated wb_backup LOGIN and holds its credentials separately.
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
GRANT UPDATE (operation, max_age_seconds, issue, database_at) ON public.recovery_state TO wb_backup;
GRANT INSERT, UPDATE (epoch, sha256, point, checked_at, reason) ON public.protection_checks TO wb_backup;
-- A failed audit can revoke this point, never certify one or overwrite a newer one.
CREATE FUNCTION public.wb_invalidate_point(uuid, text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp
BEGIN ATOMIC
    UPDATE public.recovery_state SET verified_point = NULL
    WHERE origin = $1 AND verified_point = $2 AND operation IS NULL AND hold IS NULL;
END;
REVOKE ALL ON FUNCTION public.wb_invalidate_point(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.wb_invalidate_point(uuid, text) TO wb_backup;
COMMIT;
