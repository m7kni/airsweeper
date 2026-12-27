-- This is a local simulation. Rebuilding the derived schema removes the simulation,
-- including its allowance, and returns it to off. A restart does neither.
CREATE TABLE meaning_settings (
  one boolean PRIMARY KEY DEFAULT true CHECK (one),
  enabled boolean NOT NULL DEFAULT false, speech boolean NOT NULL DEFAULT false,
  allowed text[] NOT NULL DEFAULT '{pocsag,flex,dmr}',
  daily integer NOT NULL DEFAULT 1000 CHECK (daily BETWEEN 1 AND 1000000),
  revision bigint NOT NULL DEFAULT 0);
INSERT INTO meaning_settings DEFAULT VALUES;
CREATE TABLE meaning_spend (day date PRIMARY KEY, words integer NOT NULL CHECK (words > 0));
CREATE TABLE meaning_index (
  model text NOT NULL, digest bytea NOT NULL, concepts text[], -- null after a failed attempt
  updated timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (model,digest));
CREATE INDEX meaning_terms ON meaning_index USING gin(concepts);
