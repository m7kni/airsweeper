-- Run once as the search copy owner, including on an existing replica.
ALTER TABLE radio.budget ADD COLUMN dollars numeric;
-- Older reservations have no saved rate. Charge them at the agreed rate.
UPDATE radio.budget SET dollars=tokens*0.13/1000000;
ALTER TABLE radio.budget ALTER COLUMN dollars SET NOT NULL;
CREATE TABLE radio.embedding_send (
    model smallint NOT NULL, text_hash uuid NOT NULL, kind text NOT NULL,
    tokens integer NOT NULL, dollars numeric NOT NULL, reserved timestamptz NOT NULL,
    PRIMARY KEY(model,text_hash));
CREATE TABLE radio.embedding_control (
    one boolean PRIMARY KEY DEFAULT true CHECK (one),
    enabled boolean NOT NULL DEFAULT false, speech boolean NOT NULL DEFAULT false,
    allowed text[] NOT NULL DEFAULT '{pocsag,flex,dmr}', daily integer NOT NULL DEFAULT 1000000,
    revision bigint NOT NULL DEFAULT 0, gateway text NOT NULL DEFAULT '');
INSERT INTO radio.embedding_control DEFAULT VALUES;
