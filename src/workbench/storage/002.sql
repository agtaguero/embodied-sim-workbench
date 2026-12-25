-- Per-Job observations, independent of the lifetime of the active Pod binding.
CREATE TABLE native_jobs (
    project text NOT NULL,
    run_id text NOT NULL,
    attempt text NOT NULL,
    preparation boolean NOT NULL,
    job_name text NOT NULL UNIQUE,
    job_uid text UNIQUE,
    pod_uid text UNIQUE,
    phase text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}',
    started timestamptz NOT NULL DEFAULT clock_timestamp(),
    released timestamptz,
    PRIMARY KEY (project,run_id,attempt),
    FOREIGN KEY (project,run_id) REFERENCES runs
);
CREATE UNIQUE INDEX one_live_job ON native_jobs(project,run_id) WHERE released IS NULL;
