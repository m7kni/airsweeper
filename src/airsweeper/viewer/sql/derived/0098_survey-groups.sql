-- An empty result differs from a sweep imported before groups were saved.
CREATE TABLE survey_group_set (
    sweep uuid PRIMARY KEY REFERENCES sweep ON DELETE CASCADE,
    ungrouped int NOT NULL CHECK (ungrouped >= 0)
);
CREATE TABLE survey_group (
    sweep uuid NOT NULL REFERENCES survey_group_set ON DELETE CASCADE,
    number bigint NOT NULL, signature jsonb NOT NULL, size int NOT NULL CHECK (size >= 2),
    PRIMARY KEY (sweep, number)
);
CREATE INDEX survey_group_size ON survey_group(sweep, size DESC, number);
CREATE TABLE survey_member (
    sweep uuid NOT NULL, number bigint NOT NULL, signal uuid NOT NULL,
    PRIMARY KEY (sweep, signal),
    FOREIGN KEY (sweep, number) REFERENCES survey_group ON DELETE CASCADE,
    FOREIGN KEY (sweep, signal) REFERENCES sweep_signal(sweep, key) ON DELETE CASCADE
);
CREATE INDEX survey_members ON survey_member(sweep, number);
