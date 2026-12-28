-- Why the named item explains the signal, and how far the signal lies from it.
ALTER TABLE unknown_signal ADD COLUMN checked_reason text
        CHECK (checked_reason IN ('overlap','packet','sideband')),
    ADD COLUMN checked_offset_hz bigint;

-- An explanation without a reason cannot be shown. The rebuild below gives both.
UPDATE unknown_signal SET checked_key=NULL,checked_protocol=NULL WHERE checked_key IS NOT NULL;

-- Rebuild in the same transaction as the families, without recording spurious moves.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
