-- The restore the panel's data belongs to (ADR-0024 п. 2, п. 5). A restore
-- brings back change numbers lower than those the bot has already read, so
-- the change cursor of an integration names restore_id and a cursor of
-- another restore is refused (410 cursor_reset). A new installation gets
-- its own random restore_id here; `mimas-panel restore` replaces it, as the
-- owner of the schema, in the transaction that sets the recovery mark. The
-- application role only reads it.
--
-- gen_random_uuid() takes its bits from PostgreSQL's strong random source:
-- a UUID v4, like the restore_id restore makes with crypto/rand.

-- +goose Up
CREATE TABLE mimas.installation (
    singleton  boolean PRIMARY KEY DEFAULT true,
    restore_id uuid    NOT NULL,
    CONSTRAINT installation_one_row CHECK (singleton)
);
INSERT INTO mimas.installation (restore_id) VALUES (gen_random_uuid());
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON mimas.installation FROM mimas_app;
COMMENT ON COLUMN mimas.installation.singleton IS 'mimas:class=public';
COMMENT ON COLUMN mimas.installation.restore_id IS 'mimas:class=public';

-- +goose Down
DROP TABLE mimas.installation;
