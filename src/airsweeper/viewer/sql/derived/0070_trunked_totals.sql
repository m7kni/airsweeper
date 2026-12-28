-- Counts for the whole archive. Each recording can be replaced or left out independently.
CREATE TABLE trunked_channel (
    recording uuid NOT NULL, freq_hz bigint NOT NULL, system text NOT NULL, kind text NOT NULL,
    n bigint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL
);
CREATE INDEX trunked_channel_recording ON trunked_channel(recording);

CREATE TABLE trunked_party (
    recording uuid NOT NULL, party_id bigint NOT NULL, kind text NOT NULL, encrypted boolean NOT NULL,
    n bigint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL
);
CREATE INDEX trunked_party_recording ON trunked_party(recording);

CREATE TABLE trunked_pair (
    recording uuid NOT NULL, sender bigint NOT NULL, recipient bigint NOT NULL, kind text NOT NULL,
    n bigint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL
);
CREATE INDEX trunked_pair_recording ON trunked_pair(recording);

CREATE TABLE trunked_activity (
    recording uuid NOT NULL, frame_type text, activity text NOT NULL, kind text NOT NULL, n bigint NOT NULL
);
CREATE INDEX trunked_activity_recording ON trunked_activity(recording);
