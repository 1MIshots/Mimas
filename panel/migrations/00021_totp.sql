-- ADR-0023 (A2 step 4): TOTP for every role, recovery codes, restricted
-- sessions and the confirmation of dangerous operations.
--
--  * A TOTP seed is 20 random bytes encrypted under the DEK totp-seed
--    (ADR-0027): the application creates the row id before it encrypts, and
--    the row is written with its ciphertext in one INSERT. A seed is pending
--    until the first right code, then confirmed; an account has at most one
--    of each. last_step is the step of the last accepted code: only a code
--    of a later step is accepted, by one conditional UPDATE.
--  * Recovery codes: only SHA-256 of their 80 bits; used_at spends one.
--  * A session has a stage. "full" is the only one that reaches the API.
--    "second_factor": the password was right, only a code may follow (five
--    minutes). "enrollment": an account without TOTP, it may only enable
--    TOTP. "recovery": a recovery code was used, it may only enroll a new
--    seed. The database refuses a full session of an account without a
--    confirmed seed, whatever the application does.
--  * confirmed_until: a TOTP confirmation of dangerous operations, for this
--    session only and for five minutes (п.16); only a full session has one.
--  * Safe transition: no account has TOTP yet, so every session issued
--    before this migration is revoked; the next login goes through TOTP
--    (enrollment for every existing account).

-- +goose Up
CREATE TABLE mimas.admin_totp (
    id           uuid PRIMARY KEY, -- created by the application before encryption (ADR-0027)
    admin_id     uuid NOT NULL REFERENCES mimas.admins (id),
    seed         bytea NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    confirmed_at timestamptz,
    last_step    bigint CHECK (last_step >= 0),
    CHECK ((confirmed_at IS NULL) = (last_step IS NULL))
);
CREATE UNIQUE INDEX admin_totp_confirmed ON mimas.admin_totp (admin_id) WHERE confirmed_at IS NOT NULL;
CREATE UNIQUE INDEX admin_totp_pending ON mimas.admin_totp (admin_id) WHERE confirmed_at IS NULL;
COMMENT ON COLUMN mimas.admin_totp.id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_totp.admin_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_totp.seed IS 'mimas:class=secret-encrypted;dek=totp-seed';
COMMENT ON COLUMN mimas.admin_totp.created_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_totp.confirmed_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_totp.last_step IS 'mimas:class=public';
-- The envelope check runs when the seed is written (INSERT, re-encryption);
-- spending a code changes only last_step and takes no key-registry lock.
CREATE TRIGGER mimas_envelope_seed BEFORE INSERT OR UPDATE OF seed ON mimas.admin_totp
    FOR EACH ROW EXECUTE FUNCTION mimas.check_encrypted_envelope('seed', 'totp-seed');

CREATE TABLE mimas.admin_recovery_codes (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    admin_id   uuid NOT NULL REFERENCES mimas.admins (id),
    code_hash  bytea NOT NULL UNIQUE CHECK (octet_length(code_hash) = 32),
    created_at timestamptz NOT NULL DEFAULT now(),
    used_at    timestamptz
);
CREATE INDEX admin_recovery_codes_admin ON mimas.admin_recovery_codes (admin_id);
COMMENT ON COLUMN mimas.admin_recovery_codes.id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_recovery_codes.admin_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_recovery_codes.code_hash IS 'mimas:class=secret-hash';
COMMENT ON COLUMN mimas.admin_recovery_codes.created_at IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_recovery_codes.used_at IS 'mimas:class=public';

UPDATE mimas.admin_sessions SET revoked_at = now() WHERE revoked_at IS NULL;
ALTER TABLE mimas.admin_sessions ADD COLUMN stage text NOT NULL DEFAULT 'full';
ALTER TABLE mimas.admin_sessions ALTER COLUMN stage DROP DEFAULT;
ALTER TABLE mimas.admin_sessions ADD CONSTRAINT admin_sessions_stage
    CHECK (stage IN ('full', 'second_factor', 'enrollment', 'recovery'));
ALTER TABLE mimas.admin_sessions ADD COLUMN confirmed_until timestamptz;
ALTER TABLE mimas.admin_sessions ADD CONSTRAINT admin_sessions_confirmed_full CHECK (confirmed_until IS NULL OR stage = 'full');
COMMENT ON COLUMN mimas.admin_sessions.stage IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_sessions.confirmed_until IS 'mimas:class=public';

-- +goose StatementBegin
CREATE FUNCTION mimas.admin_sessions_need_totp() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.stage = 'full' AND NOT EXISTS (SELECT 1 FROM mimas.admin_totp
            WHERE admin_id = NEW.admin_id AND confirmed_at IS NOT NULL) THEN
        RAISE EXCEPTION 'a full session needs a confirmed TOTP seed' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER admin_sessions_need_totp BEFORE INSERT OR UPDATE OF stage, admin_id ON mimas.admin_sessions
    FOR EACH ROW EXECUTE FUNCTION mimas.admin_sessions_need_totp();

-- +goose Down
DROP TRIGGER admin_sessions_need_totp ON mimas.admin_sessions;
DROP FUNCTION mimas.admin_sessions_need_totp();
ALTER TABLE mimas.admin_sessions DROP COLUMN confirmed_until;
ALTER TABLE mimas.admin_sessions DROP COLUMN stage;
DROP TABLE mimas.admin_recovery_codes;
DROP TABLE mimas.admin_totp;
