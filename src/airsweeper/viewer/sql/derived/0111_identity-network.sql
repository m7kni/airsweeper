-- Identities are scoped by network. Existing unscoped rows keep the empty network,
-- and the readers that copy parties into hourly and search rows are rebuilt.
ALTER TABLE identity ADD COLUMN network text NOT NULL DEFAULT '';
ALTER TABLE identity DROP CONSTRAINT identity_scheme_value_key;
ALTER TABLE identity ADD UNIQUE (scheme, network, value);
UPDATE loaded SET stamp=NULL, failed=NULL, retry=NULL
WHERE step IN ('parties','search','trunked','trunked-totals-v2','devices-v4','viewer-days');
DELETE FROM refreshed WHERE step IN ('parties','search','trunked','trunked-totals-v2','devices-v4','viewer-days');
