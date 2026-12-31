-- Bootstrap a new, dedicated database only. Set each login's password with psql \password afterwards.
BEGIN;
CREATE EXTENSION IF NOT EXISTS pg_search;
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS vector;

CREATE ROLE radio_loader LOGIN;
CREATE ROLE viewer_read LOGIN;
CREATE ROLE viewer_edit LOGIN;
CREATE ROLE radio_maintenance LOGIN;
CREATE ROLE radio_backup LOGIN;
CREATE ROLE radio_embedding LOGIN;
CREATE ROLE radio_speech LOGIN;

-- The image also creates the paradedb database. Application logins need only search.
REVOKE CONNECT, TEMPORARY ON DATABASE postgres, paradedb, template1, search FROM PUBLIC;
GRANT CONNECT ON DATABASE search TO radio_loader, viewer_read, viewer_edit, radio_maintenance, radio_backup;
GRANT TEMPORARY ON DATABASE search TO radio_loader, viewer_edit;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA radio AUTHORIZATION radio_loader;
CREATE SCHEMA control AUTHORIZATION radio_loader;
CREATE SCHEMA viewer AUTHORIZATION viewer_edit;
CREATE SCHEMA viewer_derived AUTHORIZATION viewer_edit;

GRANT USAGE ON SCHEMA radio TO viewer_read, viewer_edit, radio_backup;
GRANT USAGE ON SCHEMA control TO viewer_read, radio_backup;
GRANT USAGE ON SCHEMA viewer, viewer_derived TO viewer_read, radio_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE radio_loader IN SCHEMA radio
    GRANT SELECT ON TABLES TO viewer_read, viewer_edit, radio_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE radio_loader IN SCHEMA control
    GRANT SELECT ON TABLES TO viewer_read, radio_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE viewer_edit IN SCHEMA viewer, viewer_derived
    GRANT SELECT ON TABLES TO viewer_read, radio_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE radio_loader IN SCHEMA radio, control
    GRANT SELECT ON SEQUENCES TO radio_backup;
ALTER DEFAULT PRIVILEGES FOR ROLE viewer_edit IN SCHEMA viewer, viewer_derived
    GRANT SELECT ON SEQUENCES TO radio_backup;

-- CREATE INDEX CONCURRENTLY requires the table owner's rights. Use a separate
-- maintenance login, with no ownership or write access in the viewer schemas.
GRANT radio_loader TO radio_maintenance;
GRANT USAGE ON SCHEMA viewer_derived TO radio_maintenance;
ALTER DEFAULT PRIVILEGES FOR ROLE viewer_edit IN SCHEMA viewer_derived
    GRANT MAINTAIN ON TABLES TO radio_maintenance;
COMMIT;
