-- Unread call matches, including the other tunings of each matching call.
-- Keep only the public fields shown in the inbox. The permanent receipts in
-- alert_key stay separate. A regroup must never create a second delivery.
CREATE TABLE alert_call (
    follow uuid NOT NULL REFERENCES follow ON DELETE CASCADE,
    recording uuid NOT NULL, key text NOT NULL, item jsonb NOT NULL,
    counted boolean NOT NULL, waiting boolean NOT NULL,
    PRIMARY KEY (follow,recording,key)
);
