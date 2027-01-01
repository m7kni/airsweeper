-- Start empty. The worker publishes each complete recount with its own count time.
CREATE TABLE viewer_derived.archive_total (
    name text PRIMARY KEY,
    as_of timestamptz NOT NULL,
    payload jsonb NOT NULL
);

-- No foreign keys to the search copy: a retained worklist must not hold up loads.
-- The Calls reader checks the live reception again before showing or playing it.
CREATE TABLE viewer_derived.speech_unit (
    generation uuid NOT NULL,
    model text NOT NULL,
    state text NOT NULL CHECK (state IN ('waiting','failed','done','no_speech','not_allowed')),
    key text NOT NULL,
    recording uuid NOT NULL,
    event bigint NOT NULL,
    uid uuid NOT NULL,
    t timestamptz NOT NULL,
    PRIMARY KEY (generation,model,event)
);
CREATE INDEX speech_unit_page ON viewer_derived.speech_unit
    (generation,model,state,t DESC,uid DESC,recording DESC) INCLUDE (event,key);
