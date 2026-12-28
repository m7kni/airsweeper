-- Convert the empty template before creating transcript views. Readers and
-- external keys still use the full hexadecimal spelling, without storing it.
ALTER TABLE event RENAME COLUMN event_key TO event_key_bytes;
ALTER TABLE event ALTER COLUMN event_key_bytes TYPE bytea USING decode(event_key_bytes,'hex');
ALTER TABLE event ADD CHECK (octet_length(event_key_bytes)=32),
    ADD COLUMN event_key text GENERATED ALWAYS AS (encode(event_key_bytes,'hex')) VIRTUAL;
