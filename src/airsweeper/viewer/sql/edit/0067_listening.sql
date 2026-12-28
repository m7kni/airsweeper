-- The owner judged these particular readings, even if the search copy later
-- replaces them. Only the sound is read again. No dependency on radio rows.
CREATE TABLE listening_test (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('transcript','words','sound','ratings')),
    seed bigint,                                -- absent on completed imports
    made timestamptz NOT NULL DEFAULT now(),
    revision uuid NOT NULL DEFAULT gen_random_uuid()
);

CREATE TABLE listening_round (
    test uuid NOT NULL REFERENCES listening_test ON DELETE CASCADE,
    place int NOT NULL CHECK (place>0),
    recording uuid,
    key text,
    source_number int,                         -- original place on a completed import
    mode text NOT NULL,
    snr_db real,
    choices jsonb NOT NULL,                    -- the order shown, including ties
    answer jsonb,
    answered timestamptz,
    PRIMARY KEY(test,place),
    UNIQUE(test,recording,key),
    CHECK ((answer IS NULL) = (answered IS NULL)),
    CHECK ((recording IS NOT NULL AND key IS NOT NULL AND source_number IS NULL)
        OR (recording IS NULL AND key IS NULL AND source_number IS NOT NULL AND answer IS NOT NULL))
);
