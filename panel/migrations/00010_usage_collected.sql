-- Freshness of usage only from a successful reading of the engine counters
-- (ADR-0021 У1): the node says collected in its delivery; the panel stores
-- the time of such a delivery by its own clock. A delivery without it or a
-- heartbeat does not refresh the usage of a node.

-- +goose Up
ALTER TABLE mimas.usage_progress ADD COLUMN collected_at timestamptz;

-- +goose Down
ALTER TABLE mimas.usage_progress DROP COLUMN collected_at;
