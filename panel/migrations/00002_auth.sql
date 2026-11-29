-- Administrator authentication (ADR-0017, MIM-SEC-001 part).
-- Only SHA-256 digests of 256-bit tokens and salted PBKDF2 hashes of
-- passwords are stored; plaintext secrets never reach the database.

-- +goose Up
CREATE TABLE mimas.admins (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    username      text        NOT NULL,
    password_hash text        NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT admins_username_format CHECK (username ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    CONSTRAINT admins_username_unique UNIQUE (username),
    CONSTRAINT admins_password_hash_format CHECK (password_hash LIKE 'pbkdf2-sha256$%')
);

CREATE TABLE mimas.setup_tokens (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash bytea       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    CONSTRAINT setup_tokens_digest CHECK (octet_length(token_hash) = 32),
    CONSTRAINT setup_tokens_hash_unique UNIQUE (token_hash),
    CONSTRAINT setup_tokens_lifetime CHECK (expires_at > created_at)
);

-- The first administrator is created once: this table holds at most one row.
CREATE TABLE mimas.panel_setup (
    singleton      boolean     PRIMARY KEY DEFAULT true,
    admin_id       uuid        NOT NULL REFERENCES mimas.admins (id) ON DELETE RESTRICT,
    setup_token_id uuid        NOT NULL REFERENCES mimas.setup_tokens (id) ON DELETE RESTRICT,
    completed_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT panel_setup_single_row CHECK (singleton)
);

CREATE TABLE mimas.admin_sessions (
    id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    admin_id     uuid        NOT NULL REFERENCES mimas.admins (id) ON DELETE RESTRICT,
    token_hash   bytea       NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    CONSTRAINT admin_sessions_digest CHECK (octet_length(token_hash) = 32),
    CONSTRAINT admin_sessions_hash_unique UNIQUE (token_hash),
    CONSTRAINT admin_sessions_lifetime CHECK (expires_at > created_at)
);
CREATE INDEX admin_sessions_admin ON mimas.admin_sessions (admin_id);

CREATE TABLE mimas.api_tokens (
    id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    name         text        NOT NULL,
    token_hash   bytea       NOT NULL,
    scopes       text[]      NOT NULL,
    created_by   uuid        NOT NULL REFERENCES mimas.admins (id) ON DELETE RESTRICT,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    last_used_at timestamptz,
    CONSTRAINT api_tokens_name_length CHECK (char_length(name) BETWEEN 1 AND 100),
    CONSTRAINT api_tokens_digest CHECK (octet_length(token_hash) = 32),
    CONSTRAINT api_tokens_hash_unique UNIQUE (token_hash),
    CONSTRAINT api_tokens_known_scopes CHECK (cardinality(scopes) > 0
        AND scopes <@ ARRAY['users:read', 'entitlements:read', 'entitlements:write']::text[]),
    CONSTRAINT api_tokens_lifetime CHECK (expires_at > created_at)
);

-- Login attempts per username, known or not, so a lock does not reveal names.
CREATE TABLE mimas.login_throttle (
    username          text        PRIMARY KEY,
    failures          integer     NOT NULL,
    window_started_at timestamptz NOT NULL,
    locked_until      timestamptz,
    last_failure_at   timestamptz NOT NULL,
    CONSTRAINT login_throttle_username_length CHECK (char_length(username) BETWEEN 1 AND 64),
    CONSTRAINT login_throttle_failures CHECK (failures >= 0)
);
CREATE INDEX login_throttle_last_failure ON mimas.login_throttle (last_failure_at);

-- +goose Down
DROP TABLE mimas.login_throttle;
DROP TABLE mimas.api_tokens;
DROP TABLE mimas.admin_sessions;
DROP TABLE mimas.panel_setup;
DROP TABLE mimas.setup_tokens;
DROP TABLE mimas.admins;
