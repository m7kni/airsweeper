-- What each receiver was meant to record. migrate.py runs this file once, inside the schema "viewer_derived".
-- A time that no row covers has an unknown schedule. It is never read as "nothing was planned".
CREATE TABLE plan (
  receiver text NOT NULL, start_t timestamptz NOT NULL, end_t timestamptz NOT NULL CHECK (end_t>start_t),
  low_hz bigint, high_hz bigint,              -- both empty: the receiver was meant to be idle
  PRIMARY KEY (receiver,start_t), CHECK ((low_hz IS NULL)=(high_hz IS NULL) AND low_hz<high_hz IS NOT FALSE));
