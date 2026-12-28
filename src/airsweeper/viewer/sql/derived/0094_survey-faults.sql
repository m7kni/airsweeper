-- Skipped candidates are a slice total, not a failure of each detector.
ALTER TABLE sweep_plan
    ADD COLUMN not_examined integer CHECK (not_examined >= 0),
    ADD COLUMN usable_hz bigint,
    ADD COLUMN gain double precision,
    ADD COLUMN floor_db double precision,
    ADD COLUMN clip double precision;

CREATE TABLE sweep_outcome (
    sweep uuid NOT NULL, position int NOT NULL, detector text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('slice','channel')),
    state text NOT NULL CHECK (state IN ('ran','failed','disabled','not examined')),
    count int NOT NULL CHECK (count >= 0),
    fault text CHECK (fault IN ('timeout','missing tool','tool failure','other','multiple')),
    CHECK ((state = 'failed') = (fault IS NOT NULL)),
    PRIMARY KEY (sweep,position,detector),
    FOREIGN KEY (sweep,position) REFERENCES sweep_plan ON DELETE CASCADE
);
