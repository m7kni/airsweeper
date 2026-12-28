-- A profile describes a setting, not a physical receiver or its serial number.
CREATE TABLE receiver_profile (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    radio text NOT NULL,
    format text NOT NULL,
    rate_hz int NOT NULL CHECK (rate_hz > 0),
    usable_hz int NOT NULL CHECK (usable_hz >= 0),
    gain double precision,
    synthetic boolean NOT NULL,
    UNIQUE NULLS NOT DISTINCT (radio, format, rate_hz, usable_hz, gain, synthetic)
);

-- A plan name can recur. The loader supplies a stable key for each run.
CREATE TABLE capture_pass (
    pass_key text PRIMARY KEY CHECK (btrim(pass_key) <> ''),
    name text NOT NULL CHECK (btrim(name) <> '')
);

-- Recordings imported from result files need neither a sidecar nor sample data.
ALTER TABLE recording
    ADD COLUMN receiver_profile_id bigint REFERENCES receiver_profile,
    ADD COLUMN capture_pass_key text REFERENCES capture_pass,
    ADD COLUMN visit int CHECK (visit >= 0),
    ADD COLUMN part int CHECK (part >= 0),
    ADD COLUMN dropped bigint CHECK (dropped >= 0);
CREATE INDEX recording_by_profile ON recording(receiver_profile_id);
CREATE INDEX recording_by_pass ON recording(capture_pass_key, visit, part);

-- File offsets count retained samples. Several losses can occur at the same offset.
CREATE TABLE capture_gap (
    recording_id int NOT NULL REFERENCES recording,
    ordinal int NOT NULL CHECK (ordinal >= 0),
    sample_offset bigint NOT NULL CHECK (sample_offset >= 0),
    missing bigint NOT NULL CHECK (missing > 0),
    PRIMARY KEY (recording_id, ordinal)
);

CREATE TABLE media_asset (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    recording_id int NOT NULL REFERENCES recording,
    tier text NOT NULL CHECK (btrim(tier) <> ''),
    relative_path text NOT NULL CHECK (
        relative_path !~ '(^|/)([.]{1,2}|)(/|$)' AND
        relative_path !~ '^[A-Za-z]:' AND strpos(relative_path, chr(92)) = 0
    ),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    UNIQUE (tier, relative_path)
);
CREATE INDEX media_asset_by_recording ON media_asset(recording_id);
