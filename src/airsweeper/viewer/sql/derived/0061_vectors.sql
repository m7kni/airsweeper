-- Simulation choices never give permission to send text. The real ledger lives in radio.
DROP TABLE meaning_settings, meaning_index, meaning_spend, coverage_meaning, coverage_passage;
-- Keep every occurrence so that a filter can select an older copy of the same text.
CREATE TABLE coverage_passage (
    recording uuid NOT NULL, day date NOT NULL, protocol text NOT NULL, field text NOT NULL,
    digest bytea NOT NULL, event bigint NOT NULL, t timestamptz NOT NULL, items bigint NOT NULL,
    PRIMARY KEY(recording,event,field,digest));
UPDATE loaded SET stamp=NULL WHERE step='text-coverage';
