-- A rebuildable snapshot from a survey. No foreign keys into the search copy:
-- even an exact frequency match does not establish the identity of a signal.
CREATE TABLE sweep (
    id uuid PRIMARY KEY, imported timestamptz NOT NULL DEFAULT now(),
    low_hz bigint NOT NULL CHECK (low_hz >= 0), cell_hz int NOT NULL CHECK (cell_hz > 0),
    radios text[] NOT NULL CHECK (cardinality(radios) BETWEEN 1 AND 16),
    main_visits int, sensitive_visits int, main int, sensitive int, additional int
);
CREATE INDEX sweep_latest ON sweep(imported DESC, id);

-- Position bounds the work for arbitrary filtering and sorting in one snapshot.
-- The public key is stable for the life of that snapshot. Levels maps each radio
-- that heard it to its strongest level above the floor (null when unmeasured).
CREATE TABLE sweep_signal (
    sweep uuid NOT NULL REFERENCES sweep ON DELETE CASCADE,
    position int NOT NULL CHECK (position BETWEEN 1 AND 100000),
    key uuid NOT NULL, scan text NOT NULL CHECK (scan IN ('main','sensitive')),
    additional boolean NOT NULL DEFAULT false CHECK (NOT additional OR scan='sensitive'),
    hz bigint NOT NULL CHECK (hz >= 0), width_hz int, type text NOT NULL, band text,
    confidence text, method text, checked text CHECK (checked IN ('passed','failed','none')),
    first_t timestamptz, last_t timestamptz, heard int, covered int, duty real,
    levels jsonb NOT NULL CHECK (jsonb_typeof(levels)='object'), hidden boolean NOT NULL DEFAULT false,
    PRIMARY KEY(sweep, position), UNIQUE(sweep, key),
    CHECK (first_t <= last_t AND heard <= covered AND covered > 0)
);
CREATE INDEX sweep_find ON sweep_signal(sweep, last_t DESC NULLS LAST, key)
    WHERE (scan='main' OR additional) AND NOT hidden;
CREATE INDEX sweep_frequency ON sweep_signal(sweep, hz, key);

CREATE TABLE sweep_hearing (
    sweep uuid NOT NULL, signal uuid NOT NULL, visit int NOT NULL CHECK (visit BETWEEN 1 AND 100000),
    at timestamptz NOT NULL, radio text NOT NULL, stage text, seconds real, hz bigint NOT NULL,
    level_db real, duty real, width_hz int, gain real, snr_db real, type text, confidence text,
    PRIMARY KEY(sweep, signal, visit),
    FOREIGN KEY (sweep,signal) REFERENCES sweep_signal(sweep,key) ON DELETE CASCADE
);
CREATE INDEX sweep_history ON sweep_hearing(sweep,signal,at DESC,visit);

-- Each trace is the maximum across visits and radios. Markers count merged
-- main and additional signals. Null bins mean no trace, even between peaks.
CREATE TABLE sweep_cell (
    sweep uuid NOT NULL REFERENCES sweep ON DELETE CASCADE,
    cell int NOT NULL CHECK (cell BETWEEN 0 AND 511),
    trace real[] NOT NULL CHECK (cardinality(trace)=128),
    markers int[] NOT NULL CHECK (cardinality(markers)=128),
    PRIMARY KEY(sweep, cell)
);
CREATE TABLE sweep_pair (
    sweep uuid NOT NULL REFERENCES sweep ON DELETE CASCADE,
    centre_hz bigint NOT NULL, a text NOT NULL, b text NOT NULL,
    difference_db real, bins int NOT NULL, PRIMARY KEY(sweep,a,b,centre_hz)
);
CREATE TABLE sweep_plan (
    sweep uuid NOT NULL REFERENCES sweep ON DELETE CASCADE,
    position int NOT NULL CHECK (position BETWEEN 1 AND 100000),
    centre_hz bigint NOT NULL, radio text NOT NULL, stage text, start_t timestamptz,
    seconds real, lost real, planned int, done int, PRIMARY KEY(sweep,position)
);
