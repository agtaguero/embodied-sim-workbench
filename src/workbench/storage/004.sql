-- The approved template for new submissions is separate from each run's immutable copy.
CREATE TABLE active_bindings (
    project text PRIMARY KEY,
    template text NOT NULL CHECK (template ~ '^[0-9a-f]{64}$')
);
