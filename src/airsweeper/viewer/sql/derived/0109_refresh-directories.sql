-- These four writers changed how they read the same recordings. Leave their rows in place
-- for the worker, including tracking for recordings that have gone. The worker invalidates
-- downstream readers when each rebuild commits. Unknown is not one of these writers.
UPDATE viewer_derived.loaded
SET stamp=NULL, failed=NULL, retry=NULL
WHERE step IN ('parties','trunked','trunked-totals','search')
    AND (stamp IS NOT NULL OR failed IS NOT NULL OR retry IS NOT NULL);
