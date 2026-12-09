-- An Administrator confirms a right by hand (ADR-0024 п. 7, п. 7а, A2 step
-- 9е-2): the owner's bot does not know the reconciliation protocol. A hand
-- confirmation is a third kind of reconciliation mark, 'admin'; the
-- reason and the Administrator are in the audit log.

-- +goose Up
ALTER TABLE mimas.reconciled_rights DROP CONSTRAINT reconciled_rights_how,
    ADD CONSTRAINT reconciled_rights_how CHECK (how IN ('event', 'confirmed', 'admin'));

-- +goose Down
DELETE FROM mimas.reconciled_rights WHERE how = 'admin';
ALTER TABLE mimas.reconciled_rights DROP CONSTRAINT reconciled_rights_how,
    ADD CONSTRAINT reconciled_rights_how CHECK (how IN ('event', 'confirmed'));
