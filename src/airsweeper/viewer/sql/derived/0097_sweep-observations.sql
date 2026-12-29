-- Older snapshots do not contain detector evidence. Reimport to see it.
ALTER TABLE sweep_observation ADD COLUMN detail jsonb CHECK (jsonb_typeof(detail) = 'object');
CREATE INDEX sweep_observation_page ON sweep_observation(sweep,signal,observation)
    WHERE detail IS NOT NULL;
