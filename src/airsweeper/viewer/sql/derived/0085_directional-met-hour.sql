-- Recount the old undirected rows from their recordings. Until then the API reads items directly.
-- The parties step owns both projections when conversation progress is installed first.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step IN ('identities','parties');
DELETE FROM refreshed WHERE step IN ('identities','parties');
ALTER TABLE met_hour DROP CONSTRAINT met_hour_pkey,
    ADD COLUMN roles text[] NOT NULL DEFAULT '{}',
    ADD COLUMN other_roles text[] NOT NULL DEFAULT '{}';
ALTER TABLE met_hour ADD PRIMARY KEY (recording,hour,identity,other,kind,roles,other_roles);
