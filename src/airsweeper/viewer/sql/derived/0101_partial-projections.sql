-- Old projections could treat a partial frame as a place, another tuning or a grant.
-- Rebuild from the stored events even when the recording has not been reloaded.
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL
WHERE step IN ('search','tunings','trunked','trunked-totals');
DELETE FROM refreshed WHERE step IN ('search','tunings','trunked','trunked-totals');
