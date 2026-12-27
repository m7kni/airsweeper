-- Only sets of two or more tunings. Like search_item, checked against the current load on read.
CREATE TABLE tuning (
    recording uuid NOT NULL, uid uuid NOT NULL, event bigint NOT NULL,
    best bigint NOT NULL, preference int NOT NULL, kind text NOT NULL,
    PRIMARY KEY (recording,uid)
);
CREATE INDEX tuning_set ON tuning(recording,best);
CREATE INDEX tuning_event ON tuning(event);
