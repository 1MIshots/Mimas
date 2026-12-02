-- Repair already migrated installations as well as fresh databases.
-- Migration 13's default DML grants are too broad for key material.
-- Rotation inserts/updates versions; removal, if needed, is an owner task.
-- +goose Up
REVOKE DELETE, TRUNCATE ON mimas.encryption_keys, mimas.keyring_control FROM mimas_app;

-- +goose Down
-- Production is forward-only. A development downgrade must not reopen
-- destructive access to encryption keys.
SELECT 1;
