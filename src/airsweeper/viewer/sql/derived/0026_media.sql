-- Which raw clips and stored spectrums there are. docs/viewer/clip-format.md describes the files.
-- An entry stays when its file has gone, so that the viewer can say what is missing.
CREATE TABLE clip_set (                       -- the newest finished set of one recording of a harvest
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, plan text NOT NULL, ordinal int NOT NULL,
  uid uuid,                                   -- the recording as the set names it, if it does
  recording uuid,                             -- none until the recording has been in the search copy
  published boolean NOT NULL DEFAULT false,   -- the recording in the search copy comes from this plan
  attempt bigint, seal text, sealed bigint,   -- the manifest that was read: its digest, and its time in nanoseconds
  stamp text,                                 -- tells without reading whether that manifest is still the same
  start timestamptz, centre_hz bigint, rate_hz int, samples bigint,
  clips int, longest bigint,                  -- the number of clips, and the samples of the recording in the longest
  state text CHECK (state IN ('available','missing','changed')), -- none if no set could be read yet
  looked timestamptz,                         -- when its files were last compared
  refused text, refused_stamp text, retry timestamptz, -- a manifest that could not be used, why, and when to try again
  UNIQUE (plan,ordinal));
CREATE INDEX clip_set_recording ON clip_set(recording);

-- "first" and "samples" count samples of the recording from its start, and "stored" those in the file.
CREATE TABLE clip (
  set_id bigint NOT NULL REFERENCES clip_set ON DELETE CASCADE, key text NOT NULL,
  first bigint NOT NULL, samples bigint NOT NULL, centre_hz bigint NOT NULL,
  width_hz real NOT NULL,                     -- the usable part, around the centre
  rate_hz int NOT NULL, stored bigint NOT NULL,
  scale double precision NOT NULL,            -- original value = stored value / scale
  start timestamptz NOT NULL,
  kept int8multirange,                        -- samples of the recording that are not silence; none if all are kept
  bytes bigint NOT NULL, sha256 text NOT NULL, meta_sha256 text NOT NULL,
  state text NOT NULL CHECK (state IN ('available','missing','changed')),
  seen bigint NOT NULL,                       -- a file with a later time than this and the manifest is compared again
  PRIMARY KEY (set_id,key));
CREATE INDEX clip_place ON clip(set_id,first);
CREATE INDEX clip_fault ON clip(set_id) WHERE state<>'available';

CREATE TABLE clip_skip (                      -- why items have no clip: counts, not single items
  set_id bigint NOT NULL REFERENCES clip_set ON DELETE CASCADE, kind text NOT NULL, protocol text NOT NULL,
  freq_hz bigint NOT NULL, detail text NOT NULL, short text, items bigint NOT NULL);
CREATE INDEX clip_skip_place ON clip_skip(set_id,freq_hz);

CREATE TABLE spectrum (
  set_id bigint PRIMARY KEY REFERENCES clip_set ON DELETE CASCADE,
  low_hz bigint NOT NULL, high_hz bigint NOT NULL, seconds double precision NOT NULL, -- from the recording's start
  levels jsonb NOT NULL,                      -- the finest first
  finest_hz double precision, finest_seconds double precision,
  bytes bigint NOT NULL, sha256 text NOT NULL, index_bytes bigint NOT NULL, index_sha256 text NOT NULL,
  state text NOT NULL CHECK (state IN ('available','missing','changed')), seen bigint NOT NULL);

CREATE TABLE original_removed (               -- recordings from which no more clips can be made
  plan text NOT NULL, ordinal int NOT NULL, recording uuid, published boolean NOT NULL DEFAULT false,
  PRIMARY KEY (plan,ordinal));
