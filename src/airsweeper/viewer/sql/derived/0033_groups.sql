-- Only public places and measurements. A faint burst has a uid, never an item key or family.
CREATE TABLE unknown_signal (
    recording uuid NOT NULL, key text NOT NULL, t timestamptz NOT NULL, family uuid,
    freq_hz bigint, bandwidth_hz real, seconds real, snr_db real, modulation text,
    symbol_rate real, deviation_hz real, repeat_seconds real,
    PRIMARY KEY(recording,key)
);
CREATE INDEX unknown_clear ON unknown_signal (t,key,recording) WHERE family IS NOT NULL;
CREATE INDEX unknown_faint ON unknown_signal (t,key,recording) WHERE family IS NULL;
CREATE INDEX unknown_family ON unknown_signal (family,t,key,recording) WHERE family IS NOT NULL;

-- Changes on the last replacement of each recording, including vanished keys.
CREATE TABLE unknown_move (
    recording uuid NOT NULL, key text NOT NULL, t timestamptz NOT NULL, family uuid NOT NULL,
    joined boolean NOT NULL, PRIMARY KEY(recording,key,joined)
);
CREATE INDEX unknown_moved ON unknown_move (family,t,key,recording,joined);
CREATE INDEX unknown_moves ON unknown_move (t,key,recording,joined);
