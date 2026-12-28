-- A steady line has a reason but no named item. Only its place says what it fits.
ALTER TABLE unknown_signal DROP CONSTRAINT unknown_signal_checked_reason_check,
    ADD CONSTRAINT unknown_signal_checked_reason_check
        CHECK (checked_reason IN ('overlap','packet','sideband','steady','receiver')),
    ADD COLUMN checked_clock text;
DROP INDEX unknown_explanations;
CREATE INDEX unknown_explanations ON unknown_signal(checked_protocol,checked_reason)
    WHERE checked_reason IS NOT NULL;

-- Rebuild in the same transaction as the families, without recording spurious moves.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
