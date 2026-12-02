-- ADR-0028: login counters keyed by HMAC-SHA-256 under a separate DEK
-- purpose `login-throttle`, with a version in every counter row. The SHA-256
-- counters of migration 15 become version 0: they are read, merged into the
-- current version and deleted, never written again. The key itself is
-- created by the first `serve` after this migration (it needs the KEK).
--
-- The database enforces (the application code checks the same first):
--  * a counter row is written only under the CURRENT login-throttle version,
--    and the writer holds a share lock on that key row, so a rotation waits
--    for attempts already running and later ones with old keys are refused
--    with serialization_failure (the panel retries with the new keys);
--  * at most two versions act at once: one writing, one being retired —
--    and the current one is not replaced while version 0 is not retired;
--  * a version is retired only after the transition window and only when
--    no counter of it remains; its creation time and identity never change.

-- +goose Up
ALTER TABLE mimas.encryption_keys DROP CONSTRAINT encryption_keys_purpose_check;
ALTER TABLE mimas.encryption_keys ADD CONSTRAINT encryption_keys_purpose_check
    CHECK (purpose IN ('node-credential','subscription-token','integration-secret','engine-private','totp-seed','login-throttle'));
CREATE UNIQUE INDEX encryption_keys_throttle_draining ON mimas.encryption_keys (purpose)
    WHERE purpose = 'login-throttle' AND NOT write_active AND retired_at IS NULL;

-- Version 0 is not a key, so its retirement is a marker of its own.
CREATE TABLE mimas.login_throttle_legacy (
    singleton  boolean PRIMARY KEY CHECK (singleton),
    retired_at timestamptz
);
INSERT INTO mimas.login_throttle_legacy (singleton, retired_at) VALUES (true, NULL);
COMMENT ON COLUMN mimas.login_throttle_legacy.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.login_throttle_legacy.retired_at IS 'mimas:class=public';
REVOKE INSERT, DELETE, TRUNCATE ON mimas.login_throttle_legacy FROM mimas_app;

ALTER TABLE mimas.login_throttle ADD COLUMN key_version bigint NOT NULL DEFAULT 0;
ALTER TABLE mimas.login_throttle ALTER COLUMN key_version DROP DEFAULT;
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_key_version CHECK (key_version >= 0);
ALTER TABLE mimas.login_throttle DROP CONSTRAINT login_throttle_pkey;
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_pkey PRIMARY KEY (key_version, name_key);
COMMENT ON COLUMN mimas.login_throttle.key_version IS 'mimas:class=public';

-- ThrottleRetention (one day) plus an hour; crypto.ThrottleTransition is
-- the same value in the code.
CREATE FUNCTION mimas.login_throttle_transition() RETURNS interval
    LANGUAGE sql IMMUTABLE AS $$ SELECT interval '25 hours' $$;

-- +goose StatementBegin
CREATE FUNCTION mimas.login_throttle_current_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM mimas.encryption_keys
        WHERE purpose = 'login-throttle' AND version = NEW.key_version AND write_active
        FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'a login counter is written only under the current login-throttle key version'
            USING ERRCODE = 'serialization_failure';
    END IF;
    RETURN NEW;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER login_throttle_current_version BEFORE INSERT OR UPDATE ON mimas.login_throttle
    FOR EACH ROW EXECUTE FUNCTION mimas.login_throttle_current_version();

-- +goose StatementBegin
CREATE FUNCTION mimas.login_throttle_key_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.purpose = 'login-throttle' AND (NOT NEW.write_active OR NEW.retired_at IS NOT NULL) THEN
            RAISE EXCEPTION 'a new login-throttle key version must be the writing one' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.purpose <> 'login-throttle' AND NEW.purpose <> 'login-throttle' THEN
        RETURN NEW;
    END IF;
    IF NEW.purpose <> OLD.purpose OR NEW.version <> OLD.version OR NEW.key_id <> OLD.key_id OR NEW.created_at <> OLD.created_at THEN
        RAISE EXCEPTION 'the identity and creation time of a login-throttle key never change' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.write_active AND NOT OLD.write_active THEN
        RAISE EXCEPTION 'a login-throttle key version never becomes the writing one again' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at THEN
        RAISE EXCEPTION 'a retired login-throttle key version stays retired' USING ERRCODE = 'check_violation';
    END IF;
    -- A rotation: version 0 counts as the version being retired until its marker says otherwise.
    IF OLD.write_active AND NOT NEW.write_active
        AND NOT EXISTS (SELECT 1 FROM mimas.login_throttle_legacy WHERE singleton AND retired_at IS NOT NULL) THEN
        RAISE EXCEPTION 'the SHA-256 login counters (version 0) are not retired yet' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM mimas.encryption_keys n
                WHERE n.purpose = 'login-throttle' AND n.version = OLD.version + 1
                AND n.created_at <= now() - mimas.login_throttle_transition()) THEN
            RAISE EXCEPTION 'the login-throttle transition window has not passed' USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM mimas.login_throttle WHERE key_version = OLD.version) THEN
            RAISE EXCEPTION 'login counters of this key version remain' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER encryption_keys_login_throttle BEFORE INSERT OR UPDATE ON mimas.encryption_keys
    FOR EACH ROW EXECUTE FUNCTION mimas.login_throttle_key_guard();

-- +goose StatementBegin
CREATE FUNCTION mimas.login_throttle_legacy_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.singleton IS DISTINCT FROM OLD.singleton THEN
        RAISE EXCEPTION 'the version 0 marker is a singleton' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.retired_at IS NOT NULL THEN
        IF NEW.retired_at IS DISTINCT FROM OLD.retired_at THEN
            RAISE EXCEPTION 'version 0 of the login counters stays retired' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.retired_at IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM mimas.encryption_keys
                WHERE purpose = 'login-throttle' AND version = 1
                AND created_at <= now() - mimas.login_throttle_transition()) THEN
            RAISE EXCEPTION 'the login-throttle transition window has not passed' USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM mimas.login_throttle WHERE key_version = 0) THEN
            RAISE EXCEPTION 'SHA-256 login counters remain' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER login_throttle_legacy_guard BEFORE UPDATE ON mimas.login_throttle_legacy
    FOR EACH ROW EXECUTE FUNCTION mimas.login_throttle_legacy_guard();

-- +goose Down
-- HMAC counters cannot become SHA-256 ones again: they are dropped.
DROP TRIGGER login_throttle_legacy_guard ON mimas.login_throttle_legacy;
DROP FUNCTION mimas.login_throttle_legacy_guard();
DROP TRIGGER encryption_keys_login_throttle ON mimas.encryption_keys;
DROP FUNCTION mimas.login_throttle_key_guard();
DROP TRIGGER login_throttle_current_version ON mimas.login_throttle;
DROP FUNCTION mimas.login_throttle_current_version();
DROP FUNCTION mimas.login_throttle_transition();
DELETE FROM mimas.login_throttle WHERE key_version <> 0;
ALTER TABLE mimas.login_throttle DROP CONSTRAINT login_throttle_pkey;
ALTER TABLE mimas.login_throttle DROP COLUMN key_version;
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_pkey PRIMARY KEY (name_key);
DROP TABLE mimas.login_throttle_legacy;
DROP INDEX mimas.encryption_keys_throttle_draining;
DELETE FROM mimas.encryption_keys WHERE purpose = 'login-throttle';
ALTER TABLE mimas.encryption_keys DROP CONSTRAINT encryption_keys_purpose_check;
ALTER TABLE mimas.encryption_keys ADD CONSTRAINT encryption_keys_purpose_check
    CHECK (purpose IN ('node-credential','subscription-token','integration-secret','engine-private','totp-seed'));
