-- An imported entry can exist without ever having had an event in the search copy.
-- A reception is shown in its collection, not among the signal types.
CREATE TABLE catalogue_entry (
    id uuid PRIMARY KEY,
    source text NOT NULL,
    slug text NOT NULL,
    reception boolean NOT NULL DEFAULT false,
    detail jsonb NOT NULL,
    UNIQUE (source, slug)
);

-- Only the importer may register a file. The browser sees its public id alone.
CREATE TABLE catalogue_file (
    id uuid PRIMARY KEY,
    entry uuid NOT NULL REFERENCES catalogue_entry ON DELETE CASCADE,
    location text NOT NULL,
    stem uuid NOT NULL
);
CREATE INDEX catalogue_files ON catalogue_file (entry);
