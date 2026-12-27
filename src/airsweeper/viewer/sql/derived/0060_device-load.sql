-- One reception total per device and tab per recording, plus one total per readable series.
-- The last reception can itself carry a reading. It still only counts as one reception.
CREATE TABLE device_total (
    recording uuid NOT NULL, meters boolean NOT NULL, scheme text NOT NULL, device text NOT NULL,
    measured boolean NOT NULL, reports bigint NOT NULL, t timestamptz NOT NULL, key text NOT NULL,
    checked text NOT NULL, encrypted boolean NOT NULL, incomplete boolean NOT NULL,
    name text, unit text, value double precision
);
CREATE INDEX device_recording ON device_total(recording);
CREATE INDEX device_page ON device_total(meters,measured,scheme,device,t DESC,key DESC,recording DESC,name);
