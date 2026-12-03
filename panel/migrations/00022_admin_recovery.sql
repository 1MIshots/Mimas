-- ADR-0026 п. 8–9 (A2 step 10г, R16): recovery of an administrator's access
-- from the host. `mimas-panel recovery-token` writes a one-time token for one
-- account into a new file; POST /api/v1/recovery spends it once (a
-- conditional UPDATE), sets a new password, resets TOTP and the recovery
-- codes and ends every session of the account. Only SHA-256 of the 256-bit
-- token is stored, as for setup tokens.
--
-- The audit gets its own actor kind "host": the change was made by whoever
-- holds the host (its files and database), not by a signed-in account.

-- +goose Up
CREATE TABLE mimas.recovery_tokens (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    admin_id   uuid        NOT NULL REFERENCES mimas.admins (id),
    token_hash bytea       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    CONSTRAINT recovery_tokens_digest CHECK (octet_length(token_hash) = 32),
    CONSTRAINT recovery_tokens_hash_unique UNIQUE (token_hash),
    CONSTRAINT recovery_tokens_lifetime CHECK (expires_at > created_at)
);
CREATE INDEX recovery_tokens_admin ON mimas.recovery_tokens (admin_id);
COMMENT ON COLUMN mimas.recovery_tokens.id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_tokens.admin_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_tokens.token_hash IS 'mimas:class=secret-hash';
COMMENT ON COLUMN mimas.recovery_tokens.created_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_tokens.expires_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.recovery_tokens.used_at IS 'mimas:class=public';

ALTER TABLE mimas.audit_events DROP CONSTRAINT audit_events_actor;
ALTER TABLE mimas.audit_events ADD CONSTRAINT audit_events_actor
    CHECK (actor_kind IN ('admin', 'api_token', 'node', 'system', 'anonymous', 'host'));

-- +goose Down
-- Rows written by the host stay in the append-only audit; the old check is
-- then added NOT VALID so that it holds for new rows without rewriting them.
ALTER TABLE mimas.audit_events DROP CONSTRAINT audit_events_actor;
ALTER TABLE mimas.audit_events ADD CONSTRAINT audit_events_actor
    CHECK (actor_kind IN ('admin', 'api_token', 'node', 'system', 'anonymous')) NOT VALID;
DROP TABLE mimas.recovery_tokens;
