-- A recording's totals and its stamp commit together. No passage text or names.
CREATE TABLE coverage_field (
    recording uuid NOT NULL, day date NOT NULL, field text NOT NULL, model text NOT NULL,
    possible bigint NOT NULL, ready bigint NOT NULL, failed bigint NOT NULL, waiting bigint NOT NULL,
    updated timestamptz, PRIMARY KEY(recording,day,field,model));
-- One group per distinct set so that naming two parties counts their shared item once.
CREATE TABLE coverage_parties (
    recording uuid NOT NULL, day date NOT NULL, parties bigint[] NOT NULL, items bigint NOT NULL);
CREATE INDEX coverage_recording ON coverage_parties(recording);
CREATE INDEX coverage_named ON coverage_parties USING gin(parties);
-- Only unpack the two boundary hours of an arbitrary time range.
CREATE TABLE coverage_gap (
    recording uuid NOT NULL, hour timestamptz NOT NULL, ready boolean NOT NULL,
    items bigint NOT NULL, times timestamptz[] NOT NULL, PRIMARY KEY(recording,hour,ready));
CREATE TABLE coverage_call (
    recording uuid PRIMARY KEY, stamp text NOT NULL);
CREATE TABLE coverage_model (
    model smallint PRIMARY KEY, texts bigint NOT NULL, counted timestamptz NOT NULL DEFAULT now());

-- Keep the newest occurrence of each passage in each bucket, and the multiplicity for totals.
CREATE TABLE coverage_passage (
    recording uuid NOT NULL, day date NOT NULL, protocol text NOT NULL, field text NOT NULL,
    digest bytea NOT NULL, words integer NOT NULL, items bigint NOT NULL,
    event bigint NOT NULL, t timestamptz NOT NULL, uid uuid NOT NULL, ready boolean NOT NULL,
    PRIMARY KEY(recording,day,protocol,field,digest));
CREATE INDEX coverage_quote ON coverage_passage(protocol,field,t DESC,uid,recording,digest) WHERE NOT ready;
CREATE INDEX coverage_short ON coverage_passage(protocol,field,words) WHERE NOT ready;
CREATE INDEX coverage_digest ON coverage_passage(digest);
CREATE TABLE coverage_meaning (
    recording uuid NOT NULL, day date NOT NULL, protocol text NOT NULL, field text NOT NULL,
    possible bigint NOT NULL, ready bigint NOT NULL, failed bigint NOT NULL, waiting bigint NOT NULL,
    updated timestamptz, PRIMARY KEY(recording,day,protocol,field));
