-- The recovery mode mark (ADR-0024 п. 3, A2 step 8). After a restore the
-- panel hands nothing out until the epoch is advanced and the nodes and the
-- rights are reconciled. restore writes the mark as the owner of the schema
-- in the transaction that brings back the data; the application role may
-- only read it, so no request and no restart of the panel lifts it. Leaving
-- the mode (step 9) gets its own rights then.
--
-- One row at most. restore_id is new for every restore (128 random bits,
-- never taken from the copy); backup_sha256 is the hash of the ciphertext
-- the administrator kept apart from the panel; phase 1 collects the
-- evidence of the nodes, phase 2 follows the accepted EpochAdvance.

-- +goose Up
CREATE TABLE mimas.recovery_mode (
    singleton         boolean     PRIMARY KEY DEFAULT true,
    restore_id        uuid        NOT NULL,
    backup_sha256     text        NOT NULL,
    backup_created_at timestamptz NOT NULL,
    phase             smallint    NOT NULL DEFAULT 1,
    started_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT recovery_mode_one_row CHECK (singleton),
    CONSTRAINT recovery_mode_backup_sha256 CHECK (backup_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT recovery_mode_phase CHECK (phase IN (1, 2))
);
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON mimas.recovery_mode FROM mimas_app;
COMMENT ON COLUMN mimas.recovery_mode.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_mode.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_mode.backup_sha256 IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_mode.backup_created_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_mode.phase IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_mode.started_at IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.recovery_mode;
