-- ADR-0023 (A2 steps 3 and 5): administrator roles, disabled accounts and
-- web sessions.
--
--  * Every account has exactly one role. Existing accounts (A1 had only
--    administrators) become administrators.
--  * A disabled account keeps its row (audit and API tokens refer to it) but
--    cannot log in; its sessions are revoked when it is disabled.
--  * A session is issued either for the Authorization header ("bearer") or
--    for the browser cookie ("cookie") and is accepted only that way. A
--    cookie session has a CSRF token of its own: a separate random value,
--    stored only as SHA-256, never derived from the session token.
--  * The database keeps at least one active administrator once any account
--    exists, at every isolation level (reviews of #43):
--      - its check takes a transaction lock first, so of two transactions
--        that change administrators at the same moment the second is
--        refused at once (serialization_failure) instead of checking a state
--        the first one is still changing;
--      - then it updates the one row of mimas.admins_guard. A transaction
--        whose snapshot predates a committed change of administrators
--        (REPEATABLE READ, SERIALIZABLE) cannot update a row changed after
--        its snapshot: PostgreSQL refuses it with serialization_failure, so
--        an old view of the administrators never decides. Under READ
--        COMMITTED every statement sees the committed state anyway;
--      - without the guard row every change is refused (fail closed).
--    The application also serializes these changes under row locks, so its
--    own requests do not meet these refusals.

-- +goose Up
ALTER TABLE mimas.admins ADD COLUMN role text NOT NULL DEFAULT 'administrator';
ALTER TABLE mimas.admins ALTER COLUMN role DROP DEFAULT;
ALTER TABLE mimas.admins ADD CONSTRAINT admins_role CHECK (role IN ('administrator', 'operator', 'read_only'));
ALTER TABLE mimas.admins ADD COLUMN disabled_at timestamptz;
COMMENT ON COLUMN mimas.admins.role IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admins.disabled_at IS 'mimas:class=public';

ALTER TABLE mimas.admin_sessions ADD COLUMN transport text NOT NULL DEFAULT 'bearer';
ALTER TABLE mimas.admin_sessions ALTER COLUMN transport DROP DEFAULT;
ALTER TABLE mimas.admin_sessions ADD COLUMN csrf_hash bytea;
ALTER TABLE mimas.admin_sessions ADD CONSTRAINT admin_sessions_transport CHECK (transport IN ('bearer', 'cookie'));
ALTER TABLE mimas.admin_sessions ADD CONSTRAINT admin_sessions_csrf
    CHECK ((transport = 'cookie') = (csrf_hash IS NOT NULL) AND (csrf_hash IS NULL OR octet_length(csrf_hash) = 32));
COMMENT ON COLUMN mimas.admin_sessions.transport IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admin_sessions.csrf_hash IS 'mimas:class=secret-hash';

CREATE TABLE mimas.admins_guard (
    singleton  boolean PRIMARY KEY CHECK (singleton),
    changed_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO mimas.admins_guard (singleton) VALUES (true);
COMMENT ON COLUMN mimas.admins_guard.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.admins_guard.changed_at IS 'mimas:class=public';
REVOKE INSERT, DELETE, TRUNCATE ON mimas.admins_guard FROM mimas_app;

-- +goose StatementBegin
CREATE FUNCTION mimas.admins_keep_an_administrator() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT pg_try_advisory_xact_lock(hashtextextended('mimas.admins_keep_an_administrator', 0)) THEN
        RAISE EXCEPTION 'another change of administrators is in progress; retry' USING ERRCODE = 'serialization_failure';
    END IF;
    UPDATE mimas.admins_guard SET changed_at = clock_timestamp() WHERE singleton;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'the guard of administrator changes is missing' USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM mimas.admins)
        AND NOT EXISTS (SELECT 1 FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL) THEN
        RAISE EXCEPTION 'at least one active administrator must remain' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER admins_keep_an_administrator AFTER UPDATE OF role, disabled_at OR DELETE ON mimas.admins
    FOR EACH STATEMENT EXECUTE FUNCTION mimas.admins_keep_an_administrator();

-- +goose Down
DROP TRIGGER admins_keep_an_administrator ON mimas.admins;
DROP FUNCTION mimas.admins_keep_an_administrator();
DROP TABLE mimas.admins_guard;
DELETE FROM mimas.admin_sessions WHERE transport = 'cookie';
ALTER TABLE mimas.admin_sessions DROP CONSTRAINT admin_sessions_csrf;
ALTER TABLE mimas.admin_sessions DROP CONSTRAINT admin_sessions_transport;
ALTER TABLE mimas.admin_sessions DROP COLUMN csrf_hash;
ALTER TABLE mimas.admin_sessions DROP COLUMN transport;
ALTER TABLE mimas.admins DROP COLUMN disabled_at;
ALTER TABLE mimas.admins DROP CONSTRAINT admins_role;
ALTER TABLE mimas.admins DROP COLUMN role;
