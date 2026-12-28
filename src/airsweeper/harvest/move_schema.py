"""Additional PostgreSQL state for a shared harvest release change.

The queue remains the lease authority. A selection records the frozen base and
work to issue, not a publication. Only the replica transaction changes winners.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS radio.harvest_move(
 plan text PRIMARY KEY, previous text NOT NULL CHECK(previous<>plan),
 evidence jsonb NOT NULL, phase text NOT NULL DEFAULT 'staged'
 CHECK(phase IN ('staged','accepting','accepted','reverting','reverted')));
CREATE UNIQUE INDEX IF NOT EXISTS harvest_one_transition ON radio.harvest_move((true))
 WHERE phase IN ('staged','accepting','reverting');
CREATE UNIQUE INDEX IF NOT EXISTS harvest_one_successor ON radio.harvest_move(previous)
 WHERE phase<>'reverted';
-- Upgrade the original one-move schema only after both new constraints are in place.
DROP INDEX IF EXISTS radio.harvest_one_move;
CREATE TABLE IF NOT EXISTS radio.harvest_selection(
 plan text REFERENCES radio.harvest_move, ordinal int,
 prior_digest text, prior_artifact bigint, prior_legacy bigint,
 prior_loaded boolean NOT NULL, decision jsonb NOT NULL,
 PRIMARY KEY(plan,ordinal),
 FOREIGN KEY(plan,ordinal) REFERENCES radio.harvest_job,
 CHECK(num_nonnulls(prior_artifact,prior_legacy) = (prior_digest IS NOT NULL)::int));
CREATE TABLE IF NOT EXISTS radio.harvest_winner(
 plan text, ordinal int, reader text, source_plan text NOT NULL,
 artifact bigint, legacy_id bigint, digest text NOT NULL,
 PRIMARY KEY(plan,ordinal,reader),
 FOREIGN KEY(plan,ordinal) REFERENCES radio.harvest_selection,
 FOREIGN KEY(source_plan,ordinal) REFERENCES radio.harvest_job,
 CHECK(num_nonnulls(artifact,legacy_id)=1));
"""

# The viewer can read older databases too. A queue keeps its own plan for
# control and the original plan for finding the recording in the replica.
ACCEPTED_ROOTS = """
WITH RECURSIVE accepted AS (
    SELECT plan,previous FROM radio.harvest_move WHERE phase='accepted'),
roots(plan,original) AS (
    SELECT plan,previous FROM accepted WHERE previous NOT IN (SELECT plan FROM accepted)
    UNION ALL
    SELECT a.plan,r.original FROM accepted a JOIN roots r ON r.plan=a.previous)
SELECT plan,original,previous FROM roots JOIN accepted USING(plan)"""
