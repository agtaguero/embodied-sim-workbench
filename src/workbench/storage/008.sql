-- Append-only provenance. Existing business versions and receipts remain unchanged.
CREATE TABLE asset_notes (
    project text NOT NULL,
    version_id text NOT NULL,
    sha256 text NOT NULL,
    label text NOT NULL,
    source text NOT NULL,
    family text CHECK (family = 'pi05'),
    training text,
    author text NOT NULL,
    submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (project,version_id),
    FOREIGN KEY (project,version_id) REFERENCES versions
);

CREATE TABLE asset_dependencies (
    project text NOT NULL,
    version_id text NOT NULL,
    dependency text NOT NULL,
    PRIMARY KEY (project,version_id,dependency),
    CHECK (version_id <> dependency),
    FOREIGN KEY (project,version_id) REFERENCES asset_notes,
    FOREIGN KEY (project,dependency) REFERENCES versions
);
CREATE INDEX asset_usage ON asset_dependencies(project,dependency);

CREATE TABLE asset_checks (
    project text NOT NULL,
    version_id text NOT NULL,
    sha256 text NOT NULL,
    checked_at timestamptz NOT NULL,
    checked_by text NOT NULL,
    valid boolean NOT NULL,
    PRIMARY KEY (project,version_id),
    FOREIGN KEY (project,version_id) REFERENCES versions
);

-- An older compatible collector checks only run_inputs. Retain referenced
-- parents through a rollback, including hidden and incompletely removed children.
CREATE FUNCTION require_unreferenced_asset() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT FROM asset_dependencies d
        JOIN versions v ON (v.project,v.id)=(d.project,d.version_id)
        WHERE (d.project,d.dependency)=(NEW.project,NEW.id)
        AND v.state<>'released'
    ) THEN
        RAISE EXCEPTION 'version retained by a dependent asset';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER retain_asset_dependencies BEFORE UPDATE OF state ON versions
    FOR EACH ROW WHEN (NEW.state='deleting' AND OLD.state<>'deleting')
    EXECUTE FUNCTION require_unreferenced_asset();
