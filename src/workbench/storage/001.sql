CREATE TABLE project_members (
    project text NOT NULL,
    subject text NOT NULL,
    access text NOT NULL CHECK (access IN ('reader','editor','owner')),
    PRIMARY KEY (project, subject)
);

-- A pending reservation owns its namespace forever, even after collection.
CREATE TABLE versions (
    project text NOT NULL,
    id text NOT NULL,
    owner_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('material','weights','result')),
    sha256 text NOT NULL,
    manifest text NOT NULL,
    external_entry text,
    batch text,
    state text NOT NULL CHECK (state IN
        ('pending','ready','hidden','deleting','released','discarding','discarded')),
    available boolean NOT NULL DEFAULT true,
    protected boolean NOT NULL DEFAULT false,
    expires_at timestamptz,
    grant_until timestamptz,
    staging_cleared boolean NOT NULL DEFAULT false,
    registered_at timestamptz,
    removed_at timestamptz,
    PRIMARY KEY (project,id),
    CHECK ((kind = 'result') = (batch IS NOT NULL)),
    CHECK ((external_entry IS NULL) = (expires_at IS NOT NULL)),
    CHECK ((registered_at IS NULL) = (state IN ('pending','discarding','discarded')))
);

CREATE TABLE transfers (
    object_key text PRIMARY KEY,
    upload_id text NOT NULL
);
CREATE TABLE parts (
    object_key text REFERENCES transfers ON DELETE CASCADE,
    part_no integer NOT NULL,
    size bigint NOT NULL,
    etag text NOT NULL,
    sha256 text NOT NULL,
    PRIMARY KEY (object_key,part_no)
);

CREATE TABLE runs (
    project text NOT NULL,
    id text NOT NULL,
    request_key text NOT NULL,
    created_by text NOT NULL,
    request text NOT NULL,
    config_sha256 text NOT NULL,
    state text NOT NULL CHECK (state IN
        ('preparing','running','cancelling','cancelled','completed')),
    next_work_id text,
    cancelled_by text,
    PRIMARY KEY (project,id),
    UNIQUE (project,request_key)
);
CREATE TABLE preparations (
    project text NOT NULL,
    run_id text NOT NULL,
    pending boolean NOT NULL DEFAULT true,
    PRIMARY KEY (project,run_id),
    FOREIGN KEY (project,run_id) REFERENCES runs
);
CREATE TABLE run_inputs (
    project text NOT NULL,
    run_id text NOT NULL,
    version_id text NOT NULL,
    PRIMARY KEY (project,run_id,version_id),
    FOREIGN KEY (project,run_id) REFERENCES runs,
    FOREIGN KEY (project,version_id) REFERENCES versions
);
CREATE INDEX input_references ON run_inputs(project,version_id);

-- Only the trusted dispatcher provisions a currently verified instance.
CREATE TABLE instances (
    project text NOT NULL,
    run_id text NOT NULL,
    attempt_id text NOT NULL,
    pod_uid text UNIQUE NOT NULL,
    valid_until timestamptz NOT NULL,
    PRIMARY KEY (project,run_id),
    FOREIGN KEY (project,run_id) REFERENCES runs
);
CREATE TABLE batches (
    project text NOT NULL,
    run_id text NOT NULL,
    batch_index bigint NOT NULL,
    version_id text NOT NULL,
    batch_sha256 text NOT NULL,
    PRIMARY KEY (project,run_id,batch_index),
    UNIQUE (project,version_id),
    FOREIGN KEY (project,run_id) REFERENCES runs,
    FOREIGN KEY (project,version_id) REFERENCES versions
);
