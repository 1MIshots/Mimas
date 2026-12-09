-- The reconciliation of rights with the bot after a restore (ADR-0024 п. 7,
-- п. 7а, A2 step 9е). A right of an integration that is not revoked in the
-- panel is reconciled in a restore when the bot's event for it was applied
-- in recovery mode ('event') or the bot confirmed its version and state
-- ('confirmed'). Marks belong to one restore_id: another restore starts
-- again. The bot's "reconciliation complete" is accepted in phase 2 only,
-- when no right of its integration is left unreconciled. Both tables are
-- only added to.

-- +goose Up
CREATE TABLE mimas.reconciled_rights (
    restore_id     uuid        NOT NULL,
    entitlement_id uuid        NOT NULL REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    how            text        NOT NULL,
    version        bigint      NOT NULL,
    reconciled_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (restore_id, entitlement_id),
    CONSTRAINT reconciled_rights_how CHECK (how IN ('event', 'confirmed')),
    CONSTRAINT reconciled_rights_version CHECK (version >= 1)
);
REVOKE UPDATE, DELETE, TRUNCATE ON mimas.reconciled_rights FROM mimas_app;
COMMENT ON COLUMN mimas.reconciled_rights.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciled_rights.entitlement_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciled_rights.how IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciled_rights.version IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciled_rights.reconciled_at IS 'mimas:class=public';

CREATE TABLE mimas.reconciliation_completions (
    restore_id   uuid        NOT NULL,
    integration  text        NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (restore_id, integration)
);
REVOKE UPDATE, DELETE, TRUNCATE ON mimas.reconciliation_completions FROM mimas_app;
COMMENT ON COLUMN mimas.reconciliation_completions.restore_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciliation_completions.integration IS 'mimas:class=public';
COMMENT ON COLUMN mimas.reconciliation_completions.completed_at IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.reconciliation_completions;
DROP TABLE mimas.reconciled_rights;
