-- What a sealed harvest recording holds beyond calls and messages.
-- Every row belongs to one recording, so a recording can be replaced or topped up on its own.
ALTER TABLE harvest_source ADD COLUMN loader smallint NOT NULL DEFAULT 1;
-- An older release replaces a recording without these rows. Mark it for another top-up.
CREATE FUNCTION harvest_source_replaced() RETURNS trigger LANGUAGE plpgsql AS
  'BEGIN NEW.loader := 1; RETURN NEW; END';
CREATE TRIGGER harvest_source_replaced BEFORE UPDATE OF digest ON harvest_source
  FOR EACH ROW EXECUTE FUNCTION harvest_source_replaced();

CREATE TABLE modulation (id smallint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text UNIQUE NOT NULL);
-- Faint energy that no reader recognised. Uncertain, so it stays out of "event".
-- The last five measurements describe the whole window it was found in. So does the strength in
-- rows from an earlier release and in empty rows.
CREATE TABLE burst (
  uid uuid NOT NULL, t timestamptz NOT NULL, sample_start bigint NOT NULL, freq_hz bigint NOT NULL,
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE,
  seconds real, bandwidth_hz real, level_db real, snr_db real,
  deviation_hz real, occupied_hz real, line_hz real,
  decoder_id smallint NOT NULL, modulation_id smallint, levels smallint,
  empty boolean NOT NULL,                     -- no burst stood out: the row covers the whole window
  detail jsonb);
CREATE INDEX burst_recording ON burst(recording_id,sample_start);
CREATE INDEX burst_frequency ON burst(freq_hz,t);

CREATE TABLE reading (                        -- which decoder searched which channel, found or not
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE, freq_hz bigint NOT NULL, width_hz int NOT NULL,
  decoder_id smallint NOT NULL REFERENCES decoder, generation int NOT NULL, reason text,
  refused int NOT NULL,                       -- windows the amateur checks turned away
  PRIMARY KEY(recording_id,freq_hz,width_hz,decoder_id));
CREATE INDEX reading_decoder ON reading(decoder_id,freq_hz);
CREATE TABLE reading_minute (
  recording_id int NOT NULL, freq_hz bigint NOT NULL, width_hz int NOT NULL, decoder_id smallint NOT NULL,
  minute int NOT NULL, state text NOT NULL, certainty text, protocol_id smallint REFERENCES protocol,
  sampled boolean,                            -- picked at random to audit the energy gate
  visits int,                                 -- windows searched
  peak_db real, checked_words int, frames int,
  passed int, failed int,                     -- packet checks, when the reader reports them
  PRIMARY KEY(recording_id,freq_hz,width_hz,decoder_id,minute),
  FOREIGN KEY(recording_id,freq_hz,width_hz,decoder_id) REFERENCES reading ON DELETE CASCADE);
-- One point per searched window. Times are seconds from the recording's start. Noise is linear power.
-- Mean and peak are dB above that noise.
CREATE TABLE channel_level (
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE, freq_hz bigint NOT NULL, width_hz int NOT NULL,
  first_s real[] NOT NULL, last_s real[] NOT NULL, noise real[] NOT NULL, mean real[] NOT NULL, peak real[] NOT NULL,
  PRIMARY KEY(recording_id,freq_hz,width_hz));
CREATE TABLE metadata_range (                 -- sample ranges where contents are deliberately not kept
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE, freq_hz bigint NOT NULL, width_hz int NOT NULL,
  first bigint NOT NULL, stop bigint NOT NULL, PRIMARY KEY(recording_id,freq_hz,width_hz,first,stop));

-- Filter counts, channel lists and hourly totals without reading "event" or "burst".
CREATE TABLE recording_activity (
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE, hour timestamptz NOT NULL, freq_hz bigint NOT NULL,
  protocol_id smallint NOT NULL, kind event_kind NOT NULL, encrypted boolean NOT NULL, checked check_state NOT NULL,
  events int NOT NULL, seconds real NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL, best_snr_db real,
  PRIMARY KEY(recording_id,hour,freq_hz,protocol_id,kind,encrypted,checked));
CREATE INDEX recording_activity_hour ON recording_activity(hour);
CREATE TABLE burst_activity (
  recording_id int NOT NULL REFERENCES recording ON DELETE CASCADE, hour timestamptz NOT NULL, freq_hz bigint NOT NULL,
  bursts int NOT NULL, empty int NOT NULL,
  seconds real NOT NULL, best_snr_db real,    -- of the bursts, not of the empty windows
  PRIMARY KEY(recording_id,hour,freq_hz));
-- Totals from an earlier full scan cannot be adjusted by recording. They refill as recordings are topped up.
DELETE FROM activity_hour;
