-- Usage after a restore (ADR-0024 п. 5, A2 step 9д-2б). The copy is older
-- than the nodes: a node dropped the batches the old panel acknowledged
-- after the copy, and the restored panel would wait for them forever. In
-- recovery mode the node's hello says up to which number it dropped its
-- batches; the panel skips them (rebase_seq) and marks the node's rights
-- uncertain. Each counter chain then takes its next reading as its new base
-- once: a chain of a counter epoch up to rebase_epoch whose last batch
-- (last_seq) is not after rebase_seq. The skipped bytes are never counted
-- as free: the rights stay uncertain.

-- +goose Up
ALTER TABLE mimas.usage_progress ADD COLUMN rebase_seq bigint;
ALTER TABLE mimas.usage_progress ADD COLUMN rebase_epoch bigint;
ALTER TABLE mimas.usage_progress ADD CONSTRAINT usage_progress_rebase
    CHECK ((rebase_seq IS NULL) = (rebase_epoch IS NULL) AND (rebase_seq IS NULL OR (rebase_seq >= 1 AND rebase_epoch >= 0)));
COMMENT ON COLUMN mimas.usage_progress.rebase_seq IS 'mimas:class=public';
COMMENT ON COLUMN mimas.usage_progress.rebase_epoch IS 'mimas:class=public';
ALTER TABLE mimas.usage_chains ADD COLUMN last_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE mimas.usage_chains ADD CONSTRAINT usage_chains_last_seq CHECK (last_seq >= 0);
COMMENT ON COLUMN mimas.usage_chains.last_seq IS 'mimas:class=public';

-- +goose Down
ALTER TABLE mimas.usage_chains DROP COLUMN last_seq;
ALTER TABLE mimas.usage_progress DROP CONSTRAINT usage_progress_rebase;
ALTER TABLE mimas.usage_progress DROP COLUMN rebase_epoch;
ALTER TABLE mimas.usage_progress DROP COLUMN rebase_seq;
