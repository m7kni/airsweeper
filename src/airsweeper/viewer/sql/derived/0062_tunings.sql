-- Revisit old groups without treating a change of algorithm as a replacement recording.
ALTER TABLE unknown_signal ADD COLUMN pattern boolean NOT NULL DEFAULT false;
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step='unknown';
DELETE FROM refreshed WHERE step='unknown';
