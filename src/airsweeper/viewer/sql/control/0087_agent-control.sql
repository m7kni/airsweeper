-- One logical radio per registration. A replacement session inherits the assignment,
-- never the previous acknowledgement. Do not store driver metadata or hardware ids.
CREATE TABLE control.agent (
    slot integer PRIMARY KEY CHECK (slot > 0),
    generation bigint NOT NULL CHECK (generation > 0),
    sequence bigint NOT NULL CHECK (sequence >= 0),
    received timestamptz NOT NULL DEFAULT clock_timestamp(),
    low_hz bigint NOT NULL,
    high_hz bigint NOT NULL CHECK (high_hz > low_hz),
    rates integer[] NOT NULL CHECK (cardinality(rates) > 0 AND 0 < ALL(rates)),
    usable double precision NOT NULL CHECK (usable > 0 AND usable <= 1),
    mode text NOT NULL DEFAULT 'roving' CHECK (mode IN ('pinned','roving')),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    applied bigint CHECK (applied BETWEEN 1 AND revision),
    centre_hz bigint CHECK (centre_hz BETWEEN low_hz AND high_hz)
);
