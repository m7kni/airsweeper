-- Only the checked item's public key and protocol. The recording is always the same.
ALTER TABLE unknown_signal ADD COLUMN checked_key text, ADD COLUMN checked_protocol text;
CREATE INDEX unknown_explanations ON unknown_signal(checked_protocol)
    WHERE checked_protocol IS NOT NULL;

-- Rebuild in the same transaction as the families, without recording spurious moves.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
