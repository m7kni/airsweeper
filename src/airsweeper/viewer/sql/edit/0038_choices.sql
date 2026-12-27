-- Full item keys with their recording identifiers, in sorted order. No reference
-- to mutable row numbers or to the conversation that first brought them together.
CREATE TABLE reception_choice (
    members text[] PRIMARY KEY,
    preferred text,
    CHECK (cardinality(members) > 1 AND (preferred IS NULL OR preferred = ANY(members)))
);
