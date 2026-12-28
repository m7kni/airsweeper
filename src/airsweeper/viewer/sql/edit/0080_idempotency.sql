-- A successful write and its exact reply commit together, under the edit lock.
CREATE TABLE idempotency (
    key text PRIMARY KEY,
    fingerprint bytea NOT NULL,
    status integer NOT NULL,
    reply bytea NOT NULL,
    expires timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '24 hours')
);
CREATE INDEX idempotency_expiry ON idempotency(expires);
