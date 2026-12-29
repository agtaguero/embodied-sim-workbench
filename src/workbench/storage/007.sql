-- The previous compatible publisher and collector know only versions.protected.
-- Keep the policy and the receipt generation in one place across a rollback.
CREATE FUNCTION version_protection() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    batch_data jsonb;
    action_source text;
BEGIN
    IF NEW.state IN ('deleting','discarding') AND OLD.state <> NEW.state THEN
        IF NOT EXISTS (SELECT FROM recovery_state WHERE operation IS NULL FOR SHARE) THEN
            RAISE EXCEPTION 'collection suspended for recovery';
        END IF;
    END IF;
    IF OLD.state='pending' AND NEW.state='ready' THEN
        IF NEW.batch IS NULL THEN
            -- User uploads. Public registrations bypass this transition.
            NEW.protected := true;
        ELSE
            batch_data := NEW.batch::jsonb;
            SELECT request::jsonb->'config'->>'action_source' INTO STRICT action_source
              FROM runs WHERE project=NEW.project AND id=batch_data->'binding'->>'run_id';
            NEW.evidence_only := action_source='policy' AND EXISTS (
                SELECT FROM jsonb_array_elements(batch_data->'results') r
                WHERE r->'source'->'version'->>'version_id'=NEW.id
                AND r->'source'->'version'->>'sha256'=NEW.sha256
            );
            NEW.protected := action_source='operator' OR NEW.evidence_only;
        END IF;
    ELSIF OLD.registered_at IS NOT NULL THEN
        IF NOT NEW.protected THEN
            NEW.evidence_only := false;
        END IF;
        IF ROW(OLD.protected,OLD.evidence_only) <> ROW(NEW.protected,NEW.evidence_only) THEN
            NEW.protection_epoch := OLD.protection_epoch + 1;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER enforce_version_protection BEFORE UPDATE OF state,protected,evidence_only ON versions
    FOR EACH ROW EXECUTE FUNCTION version_protection();
