-- Entitlement API for an external panel (ADR-0018, MIM-API-001).
-- Every event is recorded by (integration, event_id) before it is applied,
-- so a repeated event is recognised and never applied twice.

-- +goose Up
ALTER TABLE mimas.api_tokens ADD COLUMN integration text;
ALTER TABLE mimas.api_tokens ADD CONSTRAINT api_tokens_integration_format
    CHECK (integration IS NULL OR integration ~ '^[a-z0-9][a-z0-9._-]{0,63}$');
-- Tokens that could only act on rights but name no integration are useless
-- now; they are revoked so the rule below holds for every row.
UPDATE mimas.api_tokens SET revoked_at = coalesce(revoked_at, now())
    WHERE integration IS NULL AND scopes && ARRAY['entitlements:read', 'entitlements:write']::text[];
ALTER TABLE mimas.api_tokens ADD CONSTRAINT api_tokens_rights_need_integration
    CHECK (integration IS NOT NULL OR revoked_at IS NOT NULL
        OR NOT (scopes && ARRAY['entitlements:read', 'entitlements:write']::text[]));

CREATE SEQUENCE mimas.entitlement_change_seq;
ALTER TABLE mimas.entitlements ADD COLUMN change_seq bigint NOT NULL DEFAULT nextval('mimas.entitlement_change_seq');
ALTER SEQUENCE mimas.entitlement_change_seq OWNED BY mimas.entitlements.change_seq;
ALTER TABLE mimas.entitlements ADD CONSTRAINT entitlements_change_seq_unique UNIQUE (change_seq);
CREATE INDEX entitlements_integration_change ON mimas.entitlements (integration, change_seq);

CREATE TABLE mimas.entitlement_events (
    integration    text        NOT NULL,
    event_id       text        NOT NULL,
    external_id    text        NOT NULL,
    version        bigint      NOT NULL,
    request_sha256 bytea       NOT NULL,
    outcome        text,
    entitlement_id uuid        REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    applied_seq    bigint,
    received_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (integration, event_id),
    CONSTRAINT entitlement_events_event_id_format CHECK (event_id ~ '^[A-Za-z0-9._:-]{1,128}$'),
    CONSTRAINT entitlement_events_version_positive CHECK (version > 0),
    CONSTRAINT entitlement_events_digest CHECK (octet_length(request_sha256) = 32),
    CONSTRAINT entitlement_events_outcome CHECK (outcome IN ('applied', 'stale', 'user_mismatch')),
    CONSTRAINT entitlement_events_applied_seq CHECK ((outcome = 'applied') = (applied_seq IS NOT NULL))
);

-- +goose Down
DROP TABLE mimas.entitlement_events;
DROP INDEX mimas.entitlements_integration_change;
ALTER TABLE mimas.entitlements DROP CONSTRAINT entitlements_change_seq_unique;
ALTER TABLE mimas.entitlements DROP COLUMN change_seq;
ALTER TABLE mimas.api_tokens DROP CONSTRAINT api_tokens_rights_need_integration;
ALTER TABLE mimas.api_tokens DROP CONSTRAINT api_tokens_integration_format;
ALTER TABLE mimas.api_tokens DROP COLUMN integration;
