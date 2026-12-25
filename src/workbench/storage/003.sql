-- A site has one dispatcher side per database. Keep legacy foreground runs separate.
CREATE TABLE dispatch (
    project text NOT NULL,
    run_id text NOT NULL,
    seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    site text NOT NULL,
    gpu boolean NOT NULL,
    interactive boolean NOT NULL,
    ready_at timestamptz,
    paused boolean NOT NULL DEFAULT false,
    failure text,
    yielding text,
    PRIMARY KEY(project,run_id),
    FOREIGN KEY(project,run_id) REFERENCES runs
);
CREATE INDEX queue_order ON dispatch(ready_at,seq) WHERE NOT paused AND failure IS NULL;
CREATE TABLE admission (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    mode text NOT NULL CHECK (mode IN ('open','draining','closed')),
    window_id text,
    window_until timestamptz,
    CHECK ((window_id IS NULL) = (window_until IS NULL))
);
INSERT INTO admission(mode) VALUES ('open');
ALTER TABLE native_jobs ADD COLUMN expected jsonb;
ALTER TABLE native_jobs ADD COLUMN device boolean NOT NULL DEFAULT false;
ALTER TABLE native_jobs ADD COLUMN outcome text;
CREATE UNIQUE INDEX sole_device_job ON native_jobs(device) WHERE device AND released IS NULL;
CREATE INDEX pending_results ON versions(project, (batch::jsonb->'binding'->>'run_id'))
    WHERE state IN ('pending','discarding') AND batch IS NOT NULL;

-- Only explicit, checked collection decisions enter the outbox.
CREATE TABLE collection (
    project text NOT NULL,
    version_id text NOT NULL,
    requested_by text NOT NULL,
    discard boolean NOT NULL,
    due timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text,
    PRIMARY KEY(project,version_id),
    FOREIGN KEY(project,version_id) REFERENCES versions
);
