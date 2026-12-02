-- The login throttle no longer keeps the typed name (Codex review of #38):
-- people type passwords into the name field, and the throttle counts every
-- attempt, unknown names included (ADR-0017). It keeps an opaque key
-- instead: SHA-256 of "mimas-login-throttle-v1\n" || name. The lock rules
-- are unchanged — one counter per name, the same limits and windows.
--
-- What the key does not promise: with the database in hand, a short or
-- common string can be found again by trying candidates (the key has no
-- secret). A keyed hash needs the key infrastructure of A2 step 1
-- (ADR-0003, ADR-0027) and is a question for the owner.
--
-- Existing counters are converted, so no lock is lost.

-- +goose Up
ALTER TABLE mimas.login_throttle ADD COLUMN name_key bytea;
UPDATE mimas.login_throttle SET name_key = sha256(convert_to('mimas-login-throttle-v1' || chr(10) || username, 'UTF8'));
ALTER TABLE mimas.login_throttle DROP COLUMN username; -- with its primary key and length check
ALTER TABLE mimas.login_throttle ALTER COLUMN name_key SET NOT NULL;
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_pkey PRIMARY KEY (name_key);
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_name_key_length CHECK (octet_length(name_key) = 32);

-- +goose Down
-- The names cannot be recovered from the keys: the counters are dropped.
DELETE FROM mimas.login_throttle;
ALTER TABLE mimas.login_throttle DROP CONSTRAINT login_throttle_pkey;
ALTER TABLE mimas.login_throttle DROP COLUMN name_key;
ALTER TABLE mimas.login_throttle ADD COLUMN username text NOT NULL;
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_pkey PRIMARY KEY (username);
ALTER TABLE mimas.login_throttle ADD CONSTRAINT login_throttle_username_length CHECK (char_length(username) BETWEEN 1 AND 64);
