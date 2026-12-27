-- One row per distinct set of trunked activity in an hour of a recording.
-- Only boundary hours need the individual times. Party numbers are valid for this load only.
CREATE TABLE trunked_hour (
    recording uuid NOT NULL, hour timestamptz NOT NULL, protocol_id smallint NOT NULL,
    freq_hz bigint NOT NULL, kind text NOT NULL, encrypted boolean NOT NULL,
    frame_type text, activity text NOT NULL, slot text, who bigint[], sender bigint, recipient bigint,
    n bigint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL, times timestamptz[] NOT NULL,
    has_copies boolean NOT NULL
);
CREATE INDEX trunked_recording ON trunked_hour(recording);
CREATE INDEX trunked_time ON trunked_hour(hour);
CREATE INDEX trunked_copies ON trunked_hour(protocol_id) WHERE has_copies;
