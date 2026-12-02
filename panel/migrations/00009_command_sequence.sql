-- Command sequence numbers from a per-node counter (Codex upstream review,
-- 2026-11-30): max(seq) + 1 would reuse numbers once old commands are
-- removed. The counter only grows; it starts at the highest number used.

-- +goose Up
ALTER TABLE mimas.nodes ADD COLUMN command_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE mimas.nodes ADD CONSTRAINT nodes_command_seq CHECK (command_seq >= 0);
UPDATE mimas.nodes n SET command_seq = c.top FROM (SELECT node_id, max(seq) AS top FROM mimas.commands GROUP BY node_id) c
    WHERE c.node_id = n.id;

-- +goose Down
ALTER TABLE mimas.nodes DROP COLUMN command_seq;
