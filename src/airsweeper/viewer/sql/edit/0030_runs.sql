-- Inputs belong to job.spec. Only the clip endpoint may disclose a reading.
CREATE TABLE clip_run (
    job uuid PRIMARY KEY REFERENCES job(id),
    recording uuid NOT NULL,
    item_key text NOT NULL,
    made timestamptz NOT NULL DEFAULT clock_timestamp(),
    version integer,
    answer jsonb
);
CREATE INDEX clip_history ON clip_run(recording, item_key, made DESC);
