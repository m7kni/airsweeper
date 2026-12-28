-- Lines that break off together have a reason but no named item, like a steady line.
ALTER TABLE unknown_signal DROP CONSTRAINT unknown_signal_checked_reason_check,
    ADD CONSTRAINT unknown_signal_checked_reason_check CHECK (checked_reason IN
        ('overlap','measured','packet','sideband','steady','receiver','together'));

-- Rebuild the reasons without recording spurious moves.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
