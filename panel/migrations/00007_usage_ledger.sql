-- Usage ledger (ADR-0012, MIM-QUOTA-001): usage batches of a node unique by
-- (node, seq) and applied strictly in order, the cumulative counter chain per
-- (node, counter epoch, right), and the confirmed and uncertain usage of each
-- right. Bytes are bigint and never negative.

-- +goose Up
-- The highest contiguous batch a node delivered, and its newest counter epoch.
CREATE TABLE mimas.usage_progress (
    node_id       uuid        PRIMARY KEY REFERENCES mimas.nodes (id) ON DELETE RESTRICT,
    acked_seq     bigint      NOT NULL DEFAULT 0,
    counter_epoch bigint      NOT NULL DEFAULT 0,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT usage_progress_nonnegative CHECK (acked_seq >= 0 AND counter_epoch >= 0)
);

CREATE TABLE mimas.usage_batches (
    node_id        uuid        NOT NULL REFERENCES mimas.usage_progress (node_id) ON DELETE RESTRICT,
    seq            bigint      NOT NULL,
    counter_epoch  bigint      NOT NULL,
    engine_run     text        NOT NULL,
    entitlement_id uuid        NOT NULL REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    kind           text        NOT NULL,
    up             bigint      NOT NULL,
    down           bigint      NOT NULL,
    cum_up         bigint      NOT NULL,
    cum_down       bigint      NOT NULL,
    received_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, seq),
    CONSTRAINT usage_batches_seq CHECK (seq >= 1 AND counter_epoch >= 1),
    CONSTRAINT usage_batches_run CHECK (char_length(engine_run) BETWEEN 1 AND 64),
    CONSTRAINT usage_batches_kind CHECK (kind IN ('usage', 'final', 'lost')),
    CONSTRAINT usage_batches_bytes CHECK (up >= 0 AND down >= 0 AND cum_up >= up AND cum_down >= down),
    -- A lost record carries no bytes: the tail after the last durable reading is unknown.
    CONSTRAINT usage_batches_lost CHECK (kind <> 'lost' OR (up = 0 AND down = 0))
);

-- The last applied cumulative counters of one right in one counter epoch of a node.
CREATE TABLE mimas.usage_chains (
    node_id        uuid   NOT NULL REFERENCES mimas.usage_progress (node_id) ON DELETE RESTRICT,
    counter_epoch  bigint NOT NULL,
    entitlement_id uuid   NOT NULL REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    cum_up         bigint NOT NULL,
    cum_down       bigint NOT NULL,
    PRIMARY KEY (node_id, counter_epoch, entitlement_id),
    CONSTRAINT usage_chains_nonnegative CHECK (counter_epoch >= 1 AND cum_up >= 0 AND cum_down >= 0)
);

-- Confirmed usage of a right over all nodes; uncertain marks a lost tail
-- whose bytes are unknown and never counted as free (§8.1).
CREATE TABLE mimas.quota_ledger (
    entitlement_id uuid        PRIMARY KEY REFERENCES mimas.entitlements (id) ON DELETE RESTRICT,
    up             bigint      NOT NULL DEFAULT 0,
    down           bigint      NOT NULL DEFAULT 0,
    uncertain      boolean     NOT NULL DEFAULT false,
    updated_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT quota_ledger_nonnegative CHECK (up >= 0 AND down >= 0)
);

-- +goose Down
DROP TABLE mimas.quota_ledger;
DROP TABLE mimas.usage_chains;
DROP TABLE mimas.usage_batches;
DROP TABLE mimas.usage_progress;
