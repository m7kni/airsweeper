-- Why the named item explains the signal, and how far the signal lies from it.
ALTER TABLE unknown_signal ADD COLUMN checked_reason text
        CHECK (checked_reason IN ('overlap','packet','sideband')),
    ADD COLUMN checked_offset_hz bigint;

-- Rebuild in the same transaction as the families, without recording spurious moves.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
