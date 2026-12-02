-- Freshness of usage only from a successful reading of the engine counters
-- (ADR-0021 У1), and only once every batch of that reading is stored (Codex
-- review of the chain #28-#33): the node names the reading (collected.id)
-- and its last batch (collected.through); the panel stores the time by its
-- own clock when the acknowledged sequence reaches that batch, once per
-- reading. A delivery without a reading, a part of one, a repeat of the same
-- reading or a heartbeat does not refresh the usage of a node.

-- +goose Up
ALTER TABLE mimas.usage_progress ADD COLUMN collected_at timestamptz;
ALTER TABLE mimas.usage_progress ADD COLUMN collected_id bigint;

-- +goose Down
ALTER TABLE mimas.usage_progress DROP COLUMN collected_id;
ALTER TABLE mimas.usage_progress DROP COLUMN collected_at;
