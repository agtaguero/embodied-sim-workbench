-- A request is independent of its last successful read-back. A new selection
-- must not acquire the receipt of a previous selection of the same bytes.
ALTER TABLE versions
    ADD COLUMN protection_epoch bigint NOT NULL DEFAULT 0,
    ADD COLUMN evidence_only boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT evidence_scope CHECK (NOT evidence_only OR (protected AND kind='result'));

CREATE TABLE protection_checks (
    project text NOT NULL,
    version_id text NOT NULL,
    epoch bigint NOT NULL,
    sha256 text NOT NULL,
    point text NOT NULL,
    checked_at timestamptz NOT NULL,
    reason text,
    PRIMARY KEY(project,version_id),
    FOREIGN KEY(project,version_id) REFERENCES versions
);

CREATE TABLE recovery_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    origin uuid NOT NULL DEFAULT gen_random_uuid(),
    operation text,
    hold text,
    database_at timestamptz,
    max_age_seconds bigint CHECK (max_age_seconds > 0),
    verified_point text,
    issue text
);
INSERT INTO recovery_state DEFAULT VALUES;

-- No maintenance command, including an older operator client, may accidentally
-- reopen an isolated restoration or a database with a missing recovery fence.
CREATE FUNCTION require_write_authority() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.mode <> 'closed' AND NOT EXISTS (SELECT FROM recovery_state WHERE hold IS NULL) THEN
        RAISE EXCEPTION 'restoration awaiting independent verification';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER check_authority BEFORE INSERT OR UPDATE ON admission
    FOR EACH ROW EXECUTE FUNCTION require_write_authority();
