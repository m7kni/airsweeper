-- One durable watermark per recording, including removals. The editor only reads
-- this table. Never use a sequence maximum: writers can commit out of order.
CREATE TABLE dirty_recording (
    recording uuid PRIMARY KEY, revision uuid NOT NULL, words uuid, calls uuid
);

-- Keep the original recording number after deletion. Even when its calls
-- have gone, its former neighbours must be regrouped.
CREATE TABLE regroup(recording_id integer PRIMARY KEY);
INSERT INTO regroup SELECT DISTINCT recording_id FROM event WHERE kind='call';
CREATE TABLE conversation_build(one boolean PRIMARY KEY CHECK(one), version integer NOT NULL, limits jsonb NOT NULL);
CREATE TABLE conversation_window(
    protocol_id smallint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
    recordings integer[] NOT NULL, counts jsonb NOT NULL, gaps jsonb NOT NULL,
    PRIMARY KEY(protocol_id,first_t)
);
CREATE TABLE IF NOT EXISTS conversations(
    id text PRIMARY KEY, version integer NOT NULL, reason text NOT NULL,
    uncertain integer NOT NULL, start_utc timestamptz, end_utc timestamptz
);
ALTER TABLE conversations ADD COLUMN protocol_id smallint;
CREATE INDEX conversation_start ON conversations(protocol_id,start_utc);
CREATE TABLE IF NOT EXISTS conversation_members(
    conversation text REFERENCES conversations ON DELETE CASCADE,
    ordinal integer NOT NULL, call bigint PRIMARY KEY REFERENCES call(event_id) ON DELETE CASCADE,
    copy_of bigint, speaker text, gap_seconds double precision,
    UNIQUE(conversation,ordinal)
);
-- Apply to existing search copies too. A deleted call loses its own membership,
-- but another receiver must keep its place until the next grouping.
ALTER TABLE conversation_members DROP CONSTRAINT IF EXISTS conversation_members_copy_of_fkey,
    ADD CONSTRAINT conversation_members_copy_of_fkey FOREIGN KEY(copy_of)
        REFERENCES call(event_id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS conversation_member_copy ON conversation_members(copy_of) WHERE copy_of IS NOT NULL;
CREATE OR REPLACE VIEW conversation_parts AS
    SELECT g.id,g.version,g.start_utc,g.end_utc,g.reason,g.uncertain,m.ordinal,
      m.call,m.copy_of,m.speaker,m.gap_seconds,e.t,e.seconds,e.freq_hz,c.mp3
    FROM conversations g JOIN conversation_members m ON m.conversation=g.id
    JOIN event e ON e.id=m.call JOIN call c ON c.event_id=m.call;
CREATE TABLE IF NOT EXISTS conversation_limits(mode text PRIMARY KEY, seconds double precision NOT NULL);
CREATE TABLE IF NOT EXISTS conversation_gaps(
    mode text, reason text, half_seconds integer, total bigint, PRIMARY KEY(mode,reason,half_seconds));

-- Missing memberships, including cascades, are repaired by the next grouping.
CREATE FUNCTION missing_member() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO regroup SELECT DISTINCT recording_id FROM event JOIN removed_members m ON m.call=event.id
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;
CREATE TRIGGER lost_members AFTER DELETE ON conversation_members REFERENCING OLD TABLE AS removed_members
    FOR EACH STATEMENT EXECUTE FUNCTION missing_member();

-- SET NULL is an update, not a lost membership. Schedule the surviving
-- receiver too, even if its primary belonged to a different recording.
CREATE FUNCTION changed_copy() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO regroup SELECT recording_id FROM event WHERE id=NEW.call ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;
CREATE TRIGGER changed_copy AFTER UPDATE OF copy_of ON conversation_members
    FOR EACH ROW WHEN (OLD.copy_of IS DISTINCT FROM NEW.copy_of) EXECUTE FUNCTION changed_copy();

CREATE FUNCTION dirty() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
DECLARE
    rec uuid;
    item bigint;
    rid integer;
    changed uuid := gen_random_uuid();
    regroup_calls boolean := TG_NAME IN ('removed_call','call_dirty');
BEGIN
    IF TG_TABLE_NAME='recording' THEN
        rec := coalesce(NEW.uid,OLD.uid);
        -- Correcting the receiver can change copy membership without replacing a call.
        IF TG_OP='UPDATE' AND NEW.radio IS DISTINCT FROM OLD.radio THEN
            rid := NEW.id;
            regroup_calls := true;
        END IF;
    ELSIF TG_TABLE_NAME='batch' THEN
        SELECT uid INTO rec FROM recording WHERE id=coalesce(NEW.recording_id,OLD.recording_id);
    ELSIF TG_NAME='removed_call' THEN
        rid := OLD.recording_id;
        SELECT uid INTO rec FROM recording WHERE id=rid;
    ELSE
        item := coalesce(NEW.event_id,OLD.event_id);
        SELECT r.uid,r.id INTO rec,rid FROM event e JOIN recording r ON r.id=e.recording_id WHERE e.id=item;
    END IF;
    -- A cascading delete may already have removed the parent. Its own trigger
    -- has the old UUID. A transcript can change without a replacement batch.
    IF regroup_calls AND rid IS NOT NULL THEN
        INSERT INTO regroup VALUES (rid) ON CONFLICT DO NOTHING;
    END IF;
    IF rec IS NOT NULL THEN
        INSERT INTO dirty_recording(recording,revision,words,calls)
        VALUES(rec,changed,CASE WHEN TG_TABLE_NAME='document' THEN changed END,
            CASE WHEN regroup_calls THEN changed END)
        ON CONFLICT(recording) DO UPDATE SET revision=excluded.revision,
            words=coalesce(excluded.words,dirty_recording.words),
            calls=coalesce(excluded.calls,dirty_recording.calls);
        PERFORM pg_notify('viewer_load','');
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER recording_dirty AFTER INSERT OR UPDATE OR DELETE ON recording
    FOR EACH ROW EXECUTE FUNCTION dirty();
CREATE TRIGGER batch_dirty AFTER INSERT OR UPDATE OR DELETE ON batch
    FOR EACH ROW EXECUTE FUNCTION dirty();
CREATE TRIGGER call_dirty AFTER INSERT OR UPDATE OR DELETE ON call
    FOR EACH ROW EXECUTE FUNCTION dirty();
-- Monthly storage renames the table, leaving an event view for readers.
-- Attach to the table whichever installer ran first. The trigger keeps its
-- name across the rename, so dirty() can still recognise a removed call.
DO $$
BEGIN
    IF to_regclass('radio.hot_event') IS NULL THEN
        CREATE TRIGGER removed_call AFTER UPDATE OR DELETE ON event
            FOR EACH ROW WHEN (OLD.kind='call') EXECUTE FUNCTION dirty();
    ELSE
        CREATE TRIGGER removed_call AFTER UPDATE OR DELETE ON hot_event
            FOR EACH ROW WHEN (OLD.kind='call') EXECUTE FUNCTION dirty();
    END IF;
END $$;
CREATE TRIGGER words_added AFTER INSERT ON document FOR EACH ROW WHEN (NEW.part<>'message') EXECUTE FUNCTION dirty();
CREATE TRIGGER words_changed AFTER UPDATE ON document FOR EACH ROW WHEN (NEW.part<>'message' OR OLD.part<>'message') EXECUTE FUNCTION dirty();
CREATE TRIGGER words_removed AFTER DELETE ON document FOR EACH ROW WHEN (OLD.part<>'message') EXECUTE FUNCTION dirty();

-- Coverage includes failed and empty readings too, even without a document.
CREATE FUNCTION reading_dirty() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
DECLARE
    k text := coalesce(NEW.event_key,OLD.event_key);
    changed uuid := gen_random_uuid();
BEGIN
    INSERT INTO dirty_recording(recording,revision,words)
    SELECT r.uid,changed,changed FROM event e JOIN recording r ON r.id=e.recording_id
    WHERE e.uid=left(k,32)::uuid AND e.event_key=k
    ON CONFLICT(recording) DO UPDATE SET revision=excluded.revision,words=excluded.words;
    IF FOUND THEN PERFORM pg_notify('viewer_load',''); END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER reading_changed AFTER INSERT OR UPDATE OR DELETE ON transcript FOR EACH ROW EXECUTE FUNCTION reading_dirty();

CREATE TABLE model_change(one boolean PRIMARY KEY CHECK(one), revision uuid NOT NULL);
CREATE FUNCTION model_changed() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO model_change VALUES(true,gen_random_uuid())
    ON CONFLICT(one) DO UPDATE SET revision=excluded.revision;
    PERFORM pg_notify('viewer_load','');
    RETURN NULL;
END $$;
CREATE TRIGGER new_models AFTER INSERT OR UPDATE OR DELETE ON transcript_model
    FOR EACH ROW EXECUTE FUNCTION model_changed();

CREATE TABLE dirty_day(day date PRIMARY KEY, revision uuid NOT NULL);
CREATE FUNCTION days_changed() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO dirty_day SELECT day,gen_random_uuid() FROM (
        SELECT DISTINCT (e.t AT TIME ZONE 'Europe/London')::date AS day
        FROM members m JOIN event e ON e.id=m.call) days
    ON CONFLICT(day) DO UPDATE SET revision=excluded.revision;
    IF FOUND THEN PERFORM pg_notify('viewer_load',''); END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER new_days AFTER INSERT ON conversation_members REFERENCING NEW TABLE AS members
    FOR EACH STATEMENT EXECUTE FUNCTION days_changed();
CREATE TRIGGER changed_days AFTER UPDATE ON conversation_members REFERENCING NEW TABLE AS members
    FOR EACH STATEMENT EXECUTE FUNCTION days_changed();
CREATE TRIGGER lost_days AFTER DELETE ON conversation_members REFERENCING OLD TABLE AS members
    FOR EACH STATEMENT EXECUTE FUNCTION days_changed();
