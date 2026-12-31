-- Keep loaded as the first successful load. Older rows report that mark
-- until the loader commits a new one.
ALTER TABLE IF EXISTS radio.harvest_job ADD COLUMN IF NOT EXISTS last_loaded timestamptz;
