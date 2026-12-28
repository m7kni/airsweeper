-- Older snapshots have plan rows but no recording links. Never infer a link
-- from radio, tuning or time. The plan position is local to one snapshot.
ALTER TABLE sweep ADD COLUMN source_digest bytea UNIQUE,
    ADD COLUMN republished timestamptz;
-- An old snapshot can be published again without changing its public import time.
DROP INDEX sweep_latest;
CREATE INDEX sweep_latest ON sweep (coalesce(republished,imported) DESC, id);
CREATE TABLE sweep_source (
    sweep uuid NOT NULL, position int NOT NULL,
    state text NOT NULL, samples_present boolean NOT NULL,
    rate_hz bigint NOT NULL,
    PRIMARY KEY (sweep,position),
    FOREIGN KEY (sweep,position) REFERENCES sweep_plan ON DELETE CASCADE
);
ALTER TABLE sweep_hearing ADD COLUMN recording int,
    ADD FOREIGN KEY (sweep,recording) REFERENCES sweep_source ON DELETE CASCADE;
CREATE INDEX sweep_hearing_source ON sweep_hearing(sweep,recording);

-- Include weaker peaks, ungrouped observations and peaks inside other signals.
CREATE TABLE sweep_observation (
    sweep uuid NOT NULL, observation bigint NOT NULL, recording int NOT NULL,
    signal uuid, hz bigint NOT NULL, inside boolean NOT NULL,
    PRIMARY KEY (sweep,observation),
    FOREIGN KEY (sweep,recording) REFERENCES sweep_source ON DELETE CASCADE,
    FOREIGN KEY (sweep,signal) REFERENCES sweep_signal(sweep,key) ON DELETE CASCADE
);
CREATE INDEX sweep_observation_source ON sweep_observation(sweep,recording,observation);
CREATE INDEX sweep_observation_signal ON sweep_observation(sweep,signal);
