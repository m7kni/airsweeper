-- A group holds the starts on one frequency in one row of the full waterfall.
-- Retain exact times for other zoom levels and the widest extent for overlapping items.
CREATE TABLE overlay (
    recording uuid NOT NULL, freq_hz bigint NOT NULL, protocol_id smallint,
    frame boolean NOT NULL, checked text NOT NULL,
    first_s double precision NOT NULL, last_s double precision NOT NULL,
    end_s double precision, half_hz double precision NOT NULL,
    events int NOT NULL, starts double precision[] NOT NULL, ids bigint[] NOT NULL
);
CREATE INDEX overlay_window ON overlay(recording,first_s);
