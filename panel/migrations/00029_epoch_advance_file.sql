-- The signed file of an accepted EpochAdvance is kept with it (ADR-0024
-- п. 4, A2 step 9д): in phase 2 the panel hands it, and only it, to a node
-- still at the old epoch, which checks it with the key it pinned at
-- enrollment. The node trusts the signature, not the panel.
--
-- The application now calls mimas.recovery_accept_advance: it takes the
-- signed file as one more argument, runs every check of
-- mimas.recovery_advance_epoch (migration 28) and stores the file in the
-- same transaction. The application may no longer call the function of
-- migration 28 directly, so no advance is accepted without its file.

-- +goose Up
ALTER TABLE mimas.epoch_advances ADD COLUMN signed text
    CHECK (signed IS NULL OR octet_length(signed) BETWEEN 1 AND 4096);
COMMENT ON COLUMN mimas.epoch_advances.signed IS 'mimas:class=public';

-- +goose StatementBegin
CREATE FUNCTION mimas.recovery_accept_advance(p_restore_id uuid, p_backup_sha256 text, p_from bigint, p_to bigint,
    p_nonce text, p_issued_at timestamptz, p_not_after timestamptz, p_reason text, p_signed text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF p_signed IS NULL OR octet_length(p_signed) NOT BETWEEN 1 AND 4096 THEN
        RAISE EXCEPTION 'epoch advance: the signed file must be 1-4096 bytes';
    END IF;
    PERFORM mimas.recovery_advance_epoch(p_restore_id, p_backup_sha256, p_from, p_to, p_nonce, p_issued_at, p_not_after, p_reason);
    UPDATE mimas.epoch_advances SET signed = p_signed WHERE nonce = p_nonce;
END;
$$;
-- +goose StatementEnd
REVOKE ALL ON FUNCTION mimas.recovery_accept_advance(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mimas.recovery_accept_advance(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text, text) TO mimas_app;
REVOKE EXECUTE ON FUNCTION mimas.recovery_advance_epoch(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text) FROM mimas_app;

-- +goose Down
GRANT EXECUTE ON FUNCTION mimas.recovery_advance_epoch(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text) TO mimas_app;
DROP FUNCTION mimas.recovery_accept_advance(uuid, text, bigint, bigint, text, timestamptz, timestamptz, text, text);
ALTER TABLE mimas.epoch_advances DROP COLUMN signed;
