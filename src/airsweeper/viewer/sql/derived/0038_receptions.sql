-- Comparable items only, never the high volume of routine frames. No words or audio.
CREATE TABLE reception (
    recording uuid NOT NULL, key text NOT NULL, t timestamptz NOT NULL,
    signature bytea NOT NULL, evidence text NOT NULL,
    PRIMARY KEY (recording,key)
);
CREATE INDEX reception_neighbours ON reception(signature,t);

CREATE TABLE recorded_band (
    recording uuid PRIMARY KEY, band int8range NOT NULL, span tstzrange NOT NULL
);
CREATE INDEX recorded_band_frequency ON recorded_band USING gist(band);
