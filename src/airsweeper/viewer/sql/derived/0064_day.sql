-- Replace one recording at a time. Only the worker reads these contributions.
CREATE TABLE day_span (
    recording uuid NOT NULL, day date NOT NULL, band int8range, span tstzrange,
    PRIMARY KEY (recording,day)
);
CREATE INDEX day_span_date ON day_span(day);
CREATE INDEX day_span_band ON day_span USING gist(band);

CREATE TABLE day_count (
    recording uuid NOT NULL, day date NOT NULL, hz bigint NOT NULL,
    protocol text, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
    calls bigint NOT NULL, messages bigint NOT NULL, signals bigint NOT NULL,
    frames bigint NOT NULL, positions bigint NOT NULL
);
CREATE INDEX day_count_source ON day_count(recording);
CREATE INDEX day_count_frequency ON day_count(day,hz);

-- First in this recording. The next sighting anywhere can become the first after a reload.
CREATE TABLE day_seen (
    recording uuid NOT NULL, day date NOT NULL, kind text NOT NULL, scheme text NOT NULL,
    value text NOT NULL, t timestamptz NOT NULL, hz bigint, key text
);
CREATE INDEX day_seen_source ON day_seen(recording);
CREATE INDEX day_seen_date ON day_seen(day);
CREATE INDEX day_seen_subject ON day_seen(kind,scheme,value,day);

-- A non-null due time queues a new version. A reader never has to make one.
CREATE TABLE day_page (
    day date PRIMARY KEY, due timestamptz DEFAULT now(), built timestamptz, body jsonb
);
CREATE INDEX day_waiting ON day_page(due,day) WHERE due IS NOT NULL;
