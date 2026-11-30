-- Command queue to nodes (ADR-0007, MIM-NODE-002/004). A command has a
-- fixed id, a per-node sequence number without gaps, a deadline and a
-- checksum of the exact payload bytes; delivered or accepted never means
-- applied, only a final acknowledgement does.

-- +goose Up
-- Command kinds a node declared in its last hello; nothing is sent that it
-- did not declare.
ALTER TABLE mimas.nodes ADD COLUMN command_kinds text[] NOT NULL DEFAULT '{}';

CREATE TABLE mimas.commands (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    node_id        uuid        NOT NULL REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    seq            bigint      NOT NULL,
    kind           text        NOT NULL,
    payload        text        NOT NULL,
    checksum       bytea       NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    deadline       timestamptz NOT NULL,
    state          text        NOT NULL DEFAULT 'queued',
    delivered_at   timestamptz,
    delivery_count integer     NOT NULL DEFAULT 0,
    finished_at    timestamptz,
    reason         text,
    blocked_reason text,
    CONSTRAINT commands_seq_positive CHECK (seq > 0),
    CONSTRAINT commands_node_seq_unique UNIQUE (node_id, seq),
    CONSTRAINT commands_kind CHECK (kind IN ('ping')),
    CONSTRAINT commands_payload_size CHECK (octet_length(payload) BETWEEN 2 AND 16384),
    CONSTRAINT commands_checksum CHECK (octet_length(checksum) = 32),
    CONSTRAINT commands_deadline CHECK (deadline > created_at),
    CONSTRAINT commands_state CHECK (state IN ('queued', 'delivered', 'applied', 'failed', 'needs_check')),
    CONSTRAINT commands_finished CHECK ((state IN ('applied', 'failed', 'needs_check')) = (finished_at IS NOT NULL)),
    CONSTRAINT commands_delivered CHECK (state = 'queued' OR delivered_at IS NOT NULL),
    CONSTRAINT commands_reason_length CHECK (reason IS NULL OR char_length(reason) <= 500)
);
CREATE INDEX commands_open ON mimas.commands (node_id, seq) WHERE finished_at IS NULL;

-- +goose Down
DROP TABLE mimas.commands;
ALTER TABLE mimas.nodes DROP COLUMN command_kinds;
