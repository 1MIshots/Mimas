-- Users, entitlements and subscriptions (MIM-DATA-001, ADR-0011, §7.1).
-- Production migrations are forward-only (ADR-0002); Down is for development.
-- Later steps add columns and tables with expand -> migrate -> contract.

-- +goose Up
CREATE SCHEMA mimas;

CREATE TABLE mimas.users (
    id           uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    handle       text        NOT NULL,
    display_name text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT users_handle_format CHECK (handle ~ '^[a-z0-9][a-z0-9._-]{0,63}$'),
    CONSTRAINT users_display_name_length CHECK (display_name IS NULL OR char_length(display_name) BETWEEN 1 AND 200),
    CONSTRAINT users_handle_unique UNIQUE (handle)
);

-- One right belongs to one user, has exactly one writing source and a
-- monotonic version; a duplicate or stale event never widens access (MIM-API-001).
CREATE TABLE mimas.entitlements (
    id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     uuid        NOT NULL REFERENCES mimas.users (id) ON DELETE RESTRICT,
    source      text        NOT NULL,
    integration text,
    external_id text,
    version     bigint      NOT NULL,
    state       text        NOT NULL DEFAULT 'active',
    valid_until timestamptz,
    quota_bytes bigint,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT entitlements_source CHECK (source IN ('external', 'local')),
    CONSTRAINT entitlements_source_identity CHECK (
        (source = 'external' AND integration IS NOT NULL AND external_id IS NOT NULL)
        OR (source = 'local' AND integration IS NULL AND external_id IS NULL)),
    CONSTRAINT entitlements_identity_length CHECK (
        (integration IS NULL OR char_length(integration) BETWEEN 1 AND 64)
        AND (external_id IS NULL OR char_length(external_id) BETWEEN 1 AND 128)),
    CONSTRAINT entitlements_version_positive CHECK (version > 0),
    CONSTRAINT entitlements_state CHECK (state IN ('active', 'suspended', 'revoked')),
    CONSTRAINT entitlements_quota_nonnegative CHECK (quota_bytes IS NULL OR quota_bytes >= 0),
    CONSTRAINT entitlements_external_unique UNIQUE (integration, external_id),
    -- Target of the composite key below: a subscription's right is the same user's.
    CONSTRAINT entitlements_id_user UNIQUE (id, user_id)
);
CREATE INDEX entitlements_user ON mimas.entitlements (user_id);

-- A revocable way to fetch client configuration; revoking it keeps the user,
-- the right and the accounting (§7.0, §7.1). Token columns come in phase D.
CREATE TABLE mimas.subscriptions (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid        NOT NULL REFERENCES mimas.users (id) ON DELETE RESTRICT,
    entitlement_id uuid        NOT NULL,
    state          text        NOT NULL DEFAULT 'active',
    created_at     timestamptz NOT NULL DEFAULT now(),
    revoked_at     timestamptz,
    CONSTRAINT subscriptions_entitlement_of_same_user FOREIGN KEY (entitlement_id, user_id)
        REFERENCES mimas.entitlements (id, user_id) ON DELETE RESTRICT,
    CONSTRAINT subscriptions_state CHECK (state IN ('active', 'revoked')),
    CONSTRAINT subscriptions_revocation_consistent CHECK ((state = 'revoked') = (revoked_at IS NOT NULL))
);
CREATE INDEX subscriptions_user ON mimas.subscriptions (user_id);
CREATE INDEX subscriptions_entitlement ON mimas.subscriptions (entitlement_id, user_id);

-- +goose Down
DROP TABLE mimas.subscriptions;
DROP TABLE mimas.entitlements;
DROP TABLE mimas.users;
DROP SCHEMA mimas;
