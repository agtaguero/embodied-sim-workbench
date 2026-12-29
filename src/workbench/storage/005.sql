-- A CPU run pins the resolved input set. Its report is visible only at batch commit.
CREATE TABLE dataset_jobs (
    project text NOT NULL,
    run_id text NOT NULL,
    plan text NOT NULL,
    report text,
    PRIMARY KEY(project,run_id),
    FOREIGN KEY(project,run_id) REFERENCES runs
);
CREATE TABLE trajectory_labels (
    project text NOT NULL,
    version_id text NOT NULL,
    work_id text NOT NULL,
    family text NOT NULL,
    split text NOT NULL,
    fingerprint text,
    PRIMARY KEY(project,version_id,work_id),
    FOREIGN KEY(project,version_id) REFERENCES versions
);
CREATE INDEX trajectory_families ON trajectory_labels(project,family,split);
CREATE INDEX trajectory_fingerprints ON trajectory_labels(project,fingerprint,split)
    WHERE fingerprint IS NOT NULL;
