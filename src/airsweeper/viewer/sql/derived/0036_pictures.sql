-- The worker replaces these rows from the checked satellite frames of one recording.
CREATE TABLE picture (
    recording uuid NOT NULL,
    key text NOT NULL,
    event bigint NOT NULL,
    t timestamptz NOT NULL,
    first bigint,
    frequency bigint NOT NULL,
    source text NOT NULL,
    version text NOT NULL,
    channel int,
    width int NOT NULL,
    height int NOT NULL,
    frames int NOT NULL,
    lines jsonb,
    filename text NOT NULL,
    PRIMARY KEY (recording, key)
);
CREATE INDEX picture_newest ON picture (t DESC, key DESC, recording DESC);
CREATE INDEX picture_pass ON picture (recording, source, frequency, first, t);
