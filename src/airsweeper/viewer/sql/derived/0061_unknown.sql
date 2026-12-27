-- Give the space back immediately. Only clear signals have a membership history.
CREATE TEMP TABLE clear_signals ON COMMIT DROP AS
    SELECT * FROM unknown_signal WHERE family IS NOT NULL;
TRUNCATE unknown_signal;
DROP INDEX unknown_faint, unknown_clear, unknown_family;
ALTER TABLE unknown_signal ALTER COLUMN family SET NOT NULL;
INSERT INTO unknown_signal SELECT * FROM clear_signals;
-- The planner discards the old partial index condition once family is required.
CREATE INDEX unknown_clear ON unknown_signal(t,key,recording);
CREATE INDEX unknown_family ON unknown_signal(family,t,key,recording);
