-- A single idempotency key binds the whole matrix, including ordering and retention.
CREATE TABLE evaluation_sets (
    project text NOT NULL,
    request_key text NOT NULL,
    subject text NOT NULL,
    selection text NOT NULL,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(project,request_key)
);
CREATE TABLE evaluation_runs (
    project text NOT NULL,
    request_key text NOT NULL,
    ordinal integer NOT NULL CHECK(ordinal>=0),
    run_id text NOT NULL,
    PRIMARY KEY(project,request_key,ordinal),
    FOREIGN KEY(project,request_key) REFERENCES evaluation_sets,
    FOREIGN KEY(project,run_id) REFERENCES runs,
    UNIQUE(project,run_id)
);
