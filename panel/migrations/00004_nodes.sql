-- Nodes, one-time enrollment tokens and node certificates (ADR-0019,
-- MIM-NODE-001). Only SHA-256 digests of tokens are stored. Node
-- certificates are named node_certificates so that they are never confused
-- with per user x node secrets (MIM-SEC-005).

-- +goose Up
CREATE TABLE mimas.nodes (
    id               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    name             text        NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at     timestamptz,
    agent_version    text,
    protocol_version integer,
    CONSTRAINT nodes_name_format CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    CONSTRAINT nodes_name_unique UNIQUE (name),
    CONSTRAINT nodes_agent_version_length CHECK (agent_version IS NULL OR char_length(agent_version) BETWEEN 1 AND 64),
    CONSTRAINT nodes_protocol_version_positive CHECK (protocol_version IS NULL OR protocol_version > 0)
);

CREATE TABLE mimas.node_enrollment_tokens (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id    uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    token_hash bytea       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    CONSTRAINT node_enrollment_tokens_digest CHECK (octet_length(token_hash) = 32),
    CONSTRAINT node_enrollment_tokens_hash_unique UNIQUE (token_hash),
    CONSTRAINT node_enrollment_tokens_lifetime CHECK (expires_at > created_at)
);
CREATE INDEX node_enrollment_tokens_node ON mimas.node_enrollment_tokens (node_id);

CREATE TABLE mimas.node_certificates (
    id                  uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id             uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    serial              text        NOT NULL,
    cert_sha256         bytea       NOT NULL,
    enrollment_token_id uuid        NOT NULL REFERENCES mimas.node_enrollment_tokens (id) ON DELETE RESTRICT,
    issued_at           timestamptz NOT NULL DEFAULT now(),
    not_after           timestamptz NOT NULL,
    revoked_at          timestamptz,
    CONSTRAINT node_certificates_serial_format CHECK (serial ~ '^[0-9a-f]{1,40}$'),
    CONSTRAINT node_certificates_serial_unique UNIQUE (serial),
    CONSTRAINT node_certificates_digest CHECK (octet_length(cert_sha256) = 32),
    CONSTRAINT node_certificates_lifetime CHECK (not_after > issued_at)
);
-- A node has at most one current certificate; re-enrollment revokes the old one.
CREATE UNIQUE INDEX node_certificates_one_current ON mimas.node_certificates (node_id) WHERE revoked_at IS NULL;

-- +goose Down
DROP TABLE mimas.node_certificates;
DROP TABLE mimas.node_enrollment_tokens;
DROP TABLE mimas.nodes;
