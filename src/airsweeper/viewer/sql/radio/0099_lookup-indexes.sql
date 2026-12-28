-- Positions can be searched without a party. Conversations are first built
-- after the initial import; upgrade existing memberships without regrouping.
CREATE INDEX position_time ON position(t);
DO $$
BEGIN
    IF to_regclass('radio.conversation_members') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS conversation_member_copy
            ON conversation_members(copy_of) WHERE copy_of IS NOT NULL;
    END IF;
    -- A plain search copy still forbids a UID in two recordings. Cover the
    -- recording lookup in that unique index rather than adding a second tree.
    IF to_regclass('radio.event_uid') IS NOT NULL AND to_regclass('radio.harvest_source') IS NULL THEN
        DROP INDEX event_uid;
        CREATE UNIQUE INDEX event_uid ON event(uid) INCLUDE (recording_id);
    END IF;
END $$;

-- Monthly tables can already exist on upgrade, or be installed after this
-- migration. Replace the wide recording-first trees rather than duplicating
-- the UUIDs. A narrow recording key admits B-tree deduplication and still
-- serves whole-recording replacement and foreign key probes (including anchors).
CREATE PROCEDURE install_monthly_lookups() LANGUAGE plpgsql SET search_path=pg_catalog,radio AS $$
BEGIN
    IF to_regclass('radio.frame_by_uid') IS NOT NULL THEN
        RETURN;
    END IF;
    DROP INDEX radio.event_uid, radio.frame_recording_id_uid_idx, radio.archived_fact_recording_id_uid_idx;
    CREATE UNIQUE INDEX event_uid ON radio.hot_event(uid,recording_id);
    CREATE INDEX frame_by_uid ON radio.frame(uid,recording_id);
    CREATE INDEX archived_fact_by_uid ON radio.archived_fact(uid,recording_id);
    CREATE INDEX hot_event_by_recording ON radio.hot_event(recording_id);
    CREATE INDEX frame_by_recording ON radio.frame(recording_id);
    CREATE INDEX archived_fact_by_recording ON radio.archived_fact(recording_id);
END $$;
REVOKE EXECUTE ON PROCEDURE install_monthly_lookups() FROM PUBLIC;

DO $$
BEGIN
    IF to_regclass('radio.hot_event') IS NOT NULL THEN
        CALL radio.install_monthly_lookups();
    END IF;
END $$;
