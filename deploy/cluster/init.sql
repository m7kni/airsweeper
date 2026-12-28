-- Run once, after the image has initialised a new database.
CREATE EXTENSION IF NOT EXISTS pg_search;
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
    EXECUTE format('CREATE ROLE harvest_writer LOGIN PASSWORD %L',
                   trim(pg_read_file('/run/secrets/writer')));
END
$$;

CREATE SCHEMA radio AUTHORIZATION harvest_writer;
GRANT CONNECT, TEMP ON DATABASE harvest TO harvest_writer;
