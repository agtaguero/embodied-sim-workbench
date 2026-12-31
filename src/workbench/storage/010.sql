-- A pre-010 outbox row cannot prove the owner requested final removal.
-- Keep NULL distinct from a valid first protection epoch of zero.
ALTER TABLE collection ADD COLUMN release_epoch bigint
    CHECK (release_epoch IS NULL OR (NOT discard AND release_epoch >= 0));

-- An older collector ignores collection.release_epoch. Require the worker
-- starting a removal to bind it to the current version before touching S3.
-- A deletion already in progress at migration retains its original decision.
ALTER TABLE versions ADD COLUMN removal_epoch bigint;
UPDATE versions SET removal_epoch=protection_epoch WHERE state='deleting';
ALTER TABLE versions ADD CONSTRAINT versions_removal_epoch CHECK (
    state <> 'deleting' OR (removal_epoch IS NOT NULL AND removal_epoch=protection_epoch)
);
