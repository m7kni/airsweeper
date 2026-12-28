-- A follow can also be an alert. Ordinary follows retain their own shared read position.
ALTER TABLE follow
    ADD COLUMN listed boolean NOT NULL DEFAULT true,
    ADD COLUMN alert jsonb,
    ADD COLUMN alert_on boolean NOT NULL DEFAULT false,
    ADD COLUMN unread jsonb,
    ADD COLUMN seen jsonb,
    ADD COLUMN pending bigint NOT NULL DEFAULT 0;

-- Keep the public references of *all* copies. A preferred reception can change
-- when a second recording arrives. These survive rebuilding the search copy.
CREATE TABLE alert_key (
    follow uuid REFERENCES follow ON DELETE CASCADE,
    ref text NOT NULL,
    PRIMARY KEY (follow,ref)
);
