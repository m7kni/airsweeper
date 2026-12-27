-- One owner, across browsers. The read position survives a search copy rebuild:
-- an event number would not, and a time alone would lose late imports.
CREATE TABLE follow (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    filters jsonb NOT NULL,
    marked timestamptz,
    revision uuid NOT NULL
);

CREATE TABLE follow_seen (
    follow uuid REFERENCES follow ON DELETE CASCADE,
    recording uuid NOT NULL,
    key text NOT NULL,
    PRIMARY KEY (follow, recording, key)
);
