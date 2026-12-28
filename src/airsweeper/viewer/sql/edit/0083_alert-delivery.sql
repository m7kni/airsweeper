-- A queued digest no longer depends on its follows. Keep it across edits and restarts.
CREATE TABLE alert_delivery (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target bytea NOT NULL CHECK (octet_length(target) = 32),
    count bigint NOT NULL CHECK (count >= 0), -- zero is a manual test
    failures integer NOT NULL DEFAULT 0 CHECK (failures >= 0),
    -- While claimed, due is the expiry of this token's lease.
    due timestamptz NOT NULL DEFAULT now(),
    token uuid UNIQUE
);
CREATE INDEX alert_delivery_due ON alert_delivery(target, due, id);
