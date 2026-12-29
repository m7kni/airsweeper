-- Run once, after the image has initialised a new database.
CREATE EXTENSION IF NOT EXISTS pg_search;
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
    EXECUTE format('CREATE ROLE harvest_writer LOGIN PASSWORD %L',
                   trim(pg_read_file('/run/secrets/writer')));
    EXECUTE format('CREATE ROLE harvest_reader LOGIN PASSWORD %L',
                   trim(pg_read_file('/run/secrets/reader')));
END
$$;

CREATE SCHEMA radio AUTHORIZATION harvest_writer;
CREATE SCHEMA control AUTHORIZATION harvest_writer;
GRANT USAGE ON SCHEMA control TO harvest_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE harvest_writer IN SCHEMA control
    GRANT SELECT ON TABLES TO harvest_reader;
CREATE SCHEMA viewer AUTHORIZATION harvest_writer;
CREATE SCHEMA viewer_derived AUTHORIZATION harvest_writer;
GRANT CONNECT, TEMP ON DATABASE harvest TO harvest_writer;
GRANT USAGE ON SCHEMA radio TO harvest_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE harvest_writer IN SCHEMA radio
    GRANT SELECT ON TABLES TO harvest_reader;
