-- Older snapshots and independent publishers have no rows, never implicit quiet.
CREATE TABLE sweep_quiet (
    sweep uuid NOT NULL REFERENCES sweep ON DELETE CASCADE,
    centre_hz bigint NOT NULL, radio text NOT NULL, rate_hz bigint NOT NULL,
    usable_hz bigint NOT NULL, report jsonb NOT NULL,
    PRIMARY KEY (sweep, centre_hz, radio, rate_hz, usable_hz)
);
