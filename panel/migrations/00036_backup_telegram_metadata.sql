-- ADR-0029: only destination and exact credential metadata; no activation,
-- token, archive, queued work or reusable gate version is persisted here.
-- +goose Up
CREATE TABLE mimas.backup_telegram_metadata (
    singleton boolean PRIMARY KEY CHECK (singleton),
    revision bigint NOT NULL CHECK (revision >= 0),
    chat_id bigint,
    token_id uuid,
    token_revision bigint,
    CHECK ((chat_id IS NULL AND token_id IS NULL AND token_revision IS NULL)
        OR (chat_id IS NOT NULL AND chat_id > 0 AND token_id IS NOT NULL
            AND token_revision IS NOT NULL AND token_revision >= 1 AND revision >= 1))
);
COMMENT ON COLUMN mimas.backup_telegram_metadata.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.backup_telegram_metadata.revision IS 'mimas:class=public';
COMMENT ON COLUMN mimas.backup_telegram_metadata.chat_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.backup_telegram_metadata.token_id IS 'mimas:class=public';
COMMENT ON COLUMN mimas.backup_telegram_metadata.token_revision IS 'mimas:class=public';
-- Unconfigured control row only. Never seed a destination or credential.
INSERT INTO mimas.backup_telegram_metadata (singleton, revision) VALUES (true, 0);
REVOKE INSERT, DELETE, TRUNCATE ON mimas.backup_telegram_metadata FROM mimas_app;

-- No FK to token revision: token rotation must succeed independently. A stale
-- reference is retained for diagnosis/repair and the trusted loader refuses it.
-- +goose StatementBegin
CREATE FUNCTION mimas.guard_backup_telegram_metadata() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.singleton IS DISTINCT FROM OLD.singleton
        OR OLD.revision = 9223372036854775807
        OR NEW.revision::numeric <> OLD.revision::numeric + 1 THEN
        RAISE EXCEPTION 'backup delivery metadata revision must advance once' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
-- +goose StatementEnd
CREATE TRIGGER backup_telegram_metadata_guard BEFORE UPDATE ON mimas.backup_telegram_metadata
    FOR EACH ROW EXECUTE FUNCTION mimas.guard_backup_telegram_metadata();

-- +goose Down
-- Development only; production is forward-only.
DROP TABLE mimas.backup_telegram_metadata;
DROP FUNCTION mimas.guard_backup_telegram_metadata();
