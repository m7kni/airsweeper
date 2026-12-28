-- The radio ledger also serves ordinary search copies. Only a dedicated replica
-- calls this installer, after creating its burst table and indexes, before grants.
CREATE PROCEDURE install_monthly() LANGUAGE plpgsql SET search_path=radio,public AS $install$
BEGIN
    PERFORM pg_advisory_xact_lock(119323301);
    IF to_regclass('radio.harvest_source') IS NULL OR to_regclass('radio.burst') IS NULL THEN
        RAISE EXCEPTION 'monthly storage requires an empty dedicated replica';
    END IF;
    IF to_regclass('radio.frame') IS NOT NULL THEN
        IF to_regclass('radio.hot_event') IS NULL OR NOT EXISTS(SELECT FROM pg_partitioned_table
                WHERE partrelid='radio.frame'::regclass AND partstrat='r') THEN
            RAISE EXCEPTION 'incomplete monthly storage';
        END IF;
        IF EXISTS(SELECT FROM pg_partitioned_table WHERE partrelid='radio.burst'::regclass
                AND partstrat='r') THEN
            RETURN;
        END IF;
        -- A tracked calls-only replica gets a new empty burst table before
        -- top-up. Recreate just this destination without touching any events.
        LOCK TABLE burst IN ACCESS EXCLUSIVE MODE;
        IF EXISTS(TABLE burst) OR EXISTS(SELECT FROM harvest_source WHERE loader<>1) THEN
            RAISE EXCEPTION 'incomplete monthly storage';
        END IF;
    ELSE
        LOCK TABLE recording,event,burst IN ACCESS EXCLUSIVE MODE;
        IF EXISTS(TABLE recording) OR EXISTS(TABLE event) OR EXISTS(TABLE burst) THEN
            RAISE EXCEPTION 'monthly storage requires an empty dedicated replica';
        END IF;
    END IF;

ALTER TABLE burst RENAME TO empty_burst;
CREATE TABLE burst (LIKE empty_burst INCLUDING DEFAULTS,
    FOREIGN KEY(recording_id) REFERENCES recording ON DELETE CASCADE) PARTITION BY RANGE(t);
DROP TABLE empty_burst;
CREATE INDEX burst_recording ON burst(recording_id,sample_start);
CREATE INDEX burst_frequency ON burst(freq_hz,t);
CREATE INDEX burst_page ON burst(t,uid) WHERE NOT empty;
CREATE INDEX ON burst USING brin(t);
CREATE INDEX ON burst USING brin(recording_id);

IF to_regclass('radio.frame') IS NOT NULL THEN
    PERFORM ensure_telemetry_month(to_date(right(c.relname,6)||'01','YYYYMMDD')::timestamp AT TIME ZONE 'UTC')
        FROM pg_inherits i JOIN pg_class c ON i.inhrelid=c.oid WHERE i.inhparent='radio.frame'::regclass;
    RETURN;
END IF;

-- Keep the same physical parent for all the existing single-column foreign keys.
-- Only a frame that owns a child needs an anchor here. The payload lives in frame.
ALTER TABLE event RENAME TO hot_event;
ALTER TABLE hot_event ALTER COLUMN id DROP IDENTITY;
-- Avoid walking every anchor for each time lookup in the hot branch of the view.
DROP INDEX event_time, event_protocol, event_frequency, event_recording, event_fields;
CREATE INDEX event_fields ON hot_event USING gin(fields jsonb_path_ops)
    WHERE kind <> 'frame' AND fields IS NOT NULL;
CREATE INDEX event_time ON hot_event(t) WHERE kind <> 'frame';
CREATE INDEX event_protocol ON hot_event(protocol_id,t) WHERE kind <> 'frame';
CREATE INDEX event_frequency ON hot_event(freq_hz,t) WHERE kind <> 'frame';
CREATE INDEX event_recording ON hot_event(recording_id,decoder_id,sample_start) WHERE kind <> 'frame';
CREATE TABLE frame (LIKE hot_event INCLUDING DEFAULTS INCLUDING GENERATED INCLUDING CONSTRAINTS,
    CHECK(kind='frame'), PRIMARY KEY(t,id),
    FOREIGN KEY(recording_id) REFERENCES recording ON DELETE CASCADE,
    FOREIGN KEY(decoder_id) REFERENCES decoder, FOREIGN KEY(protocol_id) REFERENCES protocol
) PARTITION BY RANGE(t);
CREATE INDEX ON frame(id);
CREATE INDEX ON frame(recording_id,uid);
CREATE INDEX ON frame(freq_hz,t);
CREATE INDEX frame_protocol ON frame(protocol_id,t);
CREATE INDEX ON frame USING brin(t);
CREATE INDEX ON frame USING brin(recording_id);

-- The archive ledger commits with DETACH. Do not reopen a sealed month or
-- silently mix a new generation of rows with a previously archived one.
CREATE TABLE archived_month (
    first_day date PRIMARY KEY,
    manifest_sha256 bytea NOT NULL CHECK(octet_length(manifest_sha256)=32),
    detached_at timestamptz NOT NULL DEFAULT now()
);
-- Only non-payload metadata for the retained fact joins. Do not join the whole
-- anchor index into every viewer query, even when no month has been archived.
CREATE TABLE archived_fact (LIKE hot_event INCLUDING GENERATED,
    PRIMARY KEY(id), FOREIGN KEY(id) REFERENCES hot_event ON DELETE CASCADE);
CREATE INDEX archived_fact_time ON archived_fact(protocol_id,t);
CREATE INDEX ON archived_fact(recording_id,uid);

CREATE FUNCTION ensure_telemetry_month(at_time timestamptz) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog,radio SET timezone='UTC' AS $$
DECLARE
    first_day timestamptz := date_trunc('month',at_time);
    parent text;
    child text;
BEGIN
    IF EXISTS(SELECT FROM archived_month WHERE archived_month.first_day=date_trunc('month',at_time)::date) THEN
        RETURN;
    END IF;
    FOREACH parent IN ARRAY ARRAY['frame','burst'] LOOP
        child := parent || '_' || to_char(first_day,'YYYYMM');
        IF to_regclass('radio.'||child) IS NULL THEN
            PERFORM pg_advisory_xact_lock(119323301);
            IF to_regclass('radio.'||child) IS NULL THEN
                EXECUTE format('CREATE TABLE radio.%I PARTITION OF radio.%I
                    FOR VALUES FROM (%L) TO (%L) WITH (autovacuum_vacuum_scale_factor=0.02,
                    autovacuum_analyze_scale_factor=0.01)',child,parent,first_day,
                    first_day+interval '1 month');
            END IF;
        END IF;
    END LOOP;
END $$;

-- Prepare both destinations before COPY. An old store may have no known duration.
CREATE FUNCTION recording_months() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,radio SET timezone='UTC' AS $$
DECLARE
    month_start timestamptz := date_trunc('month',NEW.start);
    last_time timestamptz := NEW.start + coalesce(NEW.seconds,0)*interval '1 second';
BEGIN
    IF NOT isfinite(NEW.start) OR NOT isfinite(last_time) OR last_time < NEW.start THEN
        RAISE EXCEPTION 'invalid recording interval';
    END IF;
    WHILE month_start <= last_time LOOP
        PERFORM ensure_telemetry_month(month_start);
        month_start := month_start + interval '1 month';
    END LOOP;
    -- Allow a trailing observation to cross the month boundary even when the
    -- store has no duration. Keep a single empty month ready for the next load.
    PERFORM ensure_telemetry_month(month_start);
    RETURN NEW;
END $$;
CREATE TRIGGER recording_months AFTER INSERT OR UPDATE OF start,seconds ON recording
    FOR EACH ROW EXECUTE FUNCTION recording_months();

-- Keep the old row shape and serial-sequence lookup for listen_fill.sql. Call-only
-- views created before the split continue to point directly at hot_event.
-- Preserve physical row stamps for checking untouched readers on replacement.
CREATE VIEW event AS SELECT *,xmin,ctid FROM hot_event WHERE kind <> 'frame'
    UNION ALL SELECT *,xmin,ctid FROM frame
    UNION ALL SELECT *,xmin,ctid FROM archived_fact;
CREATE SEQUENCE event_id_seq OWNED BY event.id;
ALTER VIEW event ALTER COLUMN id SET DEFAULT nextval('event_id_seq');
ALTER VIEW event ALTER COLUMN encrypted SET DEFAULT false;

-- Extend the physical table only after freezing the public view's columns.
ALTER TABLE frame ADD COLUMN slot smallint, ADD COLUMN colour smallint,
    ADD COLUMN opcode smallint, ADD COLUMN manufacturer smallint,
    ADD COLUMN "grant" boolean NOT NULL, ADD COLUMN service text;
CREATE INDEX frame_control ON frame(slot,colour,opcode,"grant");

CREATE FUNCTION frame_code(value text) RETURNS smallint LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN value ~ '^[0-9]{1,5}$' THEN
        CASE WHEN value::int <= 32767 THEN value::smallint END END
$$;

-- Mirror listen_frames.frame_columns for both loader writes and SQL imports.
-- Keep JSON for detail, including outlying codes and unrecognised reader fields.
CREATE FUNCTION project_control() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,radio AS $$
DECLARE
    f jsonb := coalesce(NEW.fields,'{}');
    decoded jsonb := f->'decoded';
BEGIN
    IF jsonb_typeof(decoded)='object' THEN
        f := f || jsonb_strip_nulls(decoded);
    END IF;
    NEW.slot := frame_code(f->>'slot');
    NEW.colour := frame_code(f->>'colour');
    NEW.opcode := frame_code(f->>'opcode');
    NEW.manufacturer := frame_code(f->>'manufacturer');
    NEW.service := CASE WHEN jsonb_typeof(f->'service')='string' THEN f->>'service' END;
    NEW."grant" := coalesce(NEW.frame_type='GTC' OR f->>'grant' IS NOT NULL
        OR f->>'grants' IS NOT NULL OR (NEW.frame_type='tsbk' AND f->>'manufacturer'='0'
        AND f->>'opcode' IN ('0','2','3','4')) OR NEW.frame_type ~* '\mgrant\M'
        OR NEW.service ~* '\mgrant\M' OR (jsonb_typeof(f->'message')='string'
        AND f->>'message' ~* '\mgrant\M'),false);
    RETURN NEW;
END $$;
CREATE TRIGGER project_control BEFORE INSERT OR UPDATE ON frame
    FOR EACH ROW EXECUTE FUNCTION project_control();

-- GROUP BY id relies on the primary key, which belongs to the hot table, not the view.
CREATE OR REPLACE FUNCTION transcript_join(calls bigint[]) RETURNS void LANGUAGE sql
SET search_path=radio,public AS $$
  INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
  SELECT id,'transcript',t,freq_hz,protocol_id,body,substr(encode(sha256(convert_to(body,'UTF8')),'hex'),1,32)::uuid
  FROM (SELECT e.id,e.t,e.freq_hz,e.protocol_id,'automatic, may contain mistakes'||chr(10)
      ||string_agg(r.model||' ('||r.version||') '||r.text,chr(10) ORDER BY r.priority,r.model) body
    FROM hot_event e JOIN transcript r USING(event_key)
    WHERE e.id=ANY(calls) AND e.kind='call' AND NOT e.encrypted AND r.state='done' GROUP BY e.id) joined
  ON CONFLICT(event_id,part) DO UPDATE SET text=excluded.text,text_hash=excluded.text_hash
    WHERE document.text<>excluded.text
$$;

CREATE FUNCTION route_event() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,radio AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        IF OLD.kind='frame' THEN
            DELETE FROM frame WHERE t=OLD.t AND id=OLD.id;
        END IF;
        DELETE FROM hot_event WHERE id=OLD.id;
        RETURN OLD;
    END IF;
    NEW.event_key := encode(NEW.event_key_bytes,'hex');
    IF TG_OP='UPDATE' THEN
        IF NEW.id IS DISTINCT FROM OLD.id THEN
            RAISE EXCEPTION 'replace rather than move an event';
        END IF;
        IF (NEW.uid,NEW.recording_id) IS DISTINCT FROM (OLD.uid,OLD.recording_id) AND
           EXISTS(SELECT FROM event WHERE recording_id=NEW.recording_id AND uid=NEW.uid AND id<>OLD.id) THEN
            RAISE unique_violation USING MESSAGE='duplicate event in recording';
        END IF;
        IF OLD.kind<>'frame' AND NEW.kind='frame' THEN
            -- Keep the parent of existing child rows, not a second copy of the payload.
            INSERT INTO frame VALUES (NEW.id,NEW.t,NEW.sample_start,NEW.freq_hz,NEW.uid,
                NEW.recording_id,NEW.seconds,NEW.bandwidth_hz,NEW.snr_db,NEW.level_db,
                NEW.protocol_id,NEW.decoder_id,NEW.kind,NEW.checked,NEW.encrypted,
                NEW.frame_type,NEW.fields,NEW.raw,NEW.event_key_bytes);
            UPDATE hot_event SET (t,uid,recording_id,event_key_bytes,freq_hz,decoder_id,checked,
                protocol_id,encrypted,frame_type,kind)=(NEW.t,NEW.uid,NEW.recording_id,
                NEW.event_key_bytes,NEW.freq_hz,NEW.decoder_id,NEW.checked,NEW.protocol_id,
                NEW.encrypted,NEW.frame_type,NEW.kind), sample_start=NULL, seconds=NULL,
                bandwidth_hz=NULL, snr_db=NULL, level_db=NULL, fields=NULL, raw=NULL
                WHERE id=OLD.id;
            RETURN NEW;
        END IF;
        IF OLD.kind='frame' AND NEW.kind<>'frame' THEN
            -- Reclassification can add a call or message to a position. Promote
            -- its anchor in place, retaining all child keys and the original id.
            DELETE FROM frame WHERE t=OLD.t AND id=OLD.id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'cannot change an archived frame';
            END IF;
            INSERT INTO hot_event(id,t,freq_hz,uid,recording_id,decoder_id,kind,checked,event_key_bytes)
                VALUES(NEW.id,NEW.t,NEW.freq_hz,NEW.uid,NEW.recording_id,NEW.decoder_id,NEW.kind,
                    NEW.checked,NEW.event_key_bytes) ON CONFLICT(id) DO NOTHING;
        END IF;
        IF NEW.kind='frame' THEN
            UPDATE frame SET (t,uid,recording_id,sample_start,freq_hz,seconds,bandwidth_hz,snr_db,level_db,
                protocol_id,decoder_id,checked,encrypted,frame_type,fields,raw,event_key_bytes)=
                (NEW.t,NEW.uid,NEW.recording_id,NEW.sample_start,NEW.freq_hz,NEW.seconds,NEW.bandwidth_hz,
                NEW.snr_db,NEW.level_db,NEW.protocol_id,NEW.decoder_id,NEW.checked,NEW.encrypted,
                NEW.frame_type,NEW.fields,NEW.raw,NEW.event_key_bytes) WHERE t=OLD.t AND id=OLD.id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'cannot change an archived frame';
            END IF;
            UPDATE hot_event SET (t,uid,recording_id,event_key_bytes,freq_hz,decoder_id,checked,
                protocol_id,encrypted,frame_type)=(NEW.t,NEW.uid,NEW.recording_id,NEW.event_key_bytes,
                NEW.freq_hz,NEW.decoder_id,NEW.checked,NEW.protocol_id,NEW.encrypted,NEW.frame_type)
                WHERE id=OLD.id;
        ELSE
            UPDATE hot_event SET (t,uid,recording_id,kind,sample_start,freq_hz,seconds,bandwidth_hz,
                snr_db,level_db,protocol_id,decoder_id,checked,encrypted,frame_type,fields,raw,event_key_bytes)=
                (NEW.t,NEW.uid,NEW.recording_id,NEW.kind,NEW.sample_start,NEW.freq_hz,NEW.seconds,
                NEW.bandwidth_hz,NEW.snr_db,NEW.level_db,NEW.protocol_id,NEW.decoder_id,NEW.checked,
                NEW.encrypted,NEW.frame_type,NEW.fields,NEW.raw,NEW.event_key_bytes) WHERE id=OLD.id;
        END IF;
        RETURN NEW;
    END IF;
    IF EXISTS(SELECT FROM frame WHERE recording_id=NEW.recording_id AND uid=NEW.uid)
       OR (NEW.kind='frame' AND EXISTS(SELECT FROM hot_event
           WHERE recording_id=NEW.recording_id AND uid=NEW.uid)) THEN
        RAISE unique_violation USING MESSAGE='duplicate event in recording';
    END IF;
    IF NEW.kind='frame' THEN
        INSERT INTO frame VALUES (NEW.id,NEW.t,NEW.sample_start,NEW.freq_hz,NEW.uid,
            NEW.recording_id,NEW.seconds,NEW.bandwidth_hz,NEW.snr_db,NEW.level_db,
            NEW.protocol_id,NEW.decoder_id,NEW.kind,NEW.checked,NEW.encrypted,
            NEW.frame_type,NEW.fields,NEW.raw,NEW.event_key_bytes);
    ELSE
        INSERT INTO hot_event VALUES (NEW.id,NEW.t,NEW.sample_start,NEW.freq_hz,NEW.uid,
            NEW.recording_id,NEW.seconds,NEW.bandwidth_hz,NEW.snr_db,NEW.level_db,
            NEW.protocol_id,NEW.decoder_id,NEW.kind,NEW.checked,NEW.encrypted,
            NEW.frame_type,NEW.fields,NEW.raw,NEW.event_key_bytes);
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER route_event INSTEAD OF INSERT OR UPDATE OR DELETE ON event
    FOR EACH ROW EXECUTE FUNCTION route_event();

CREATE FUNCTION anchor_frame() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,radio AS $$
BEGIN
    IF NOT EXISTS(SELECT FROM hot_event WHERE id=NEW.event_id) THEN
        INSERT INTO hot_event(id,t,freq_hz,uid,recording_id,decoder_id,kind,checked,event_key_bytes,
                              protocol_id,encrypted,frame_type)
            SELECT id,t,freq_hz,uid,recording_id,decoder_id,kind,checked,event_key_bytes,
                   protocol_id,encrypted,frame_type FROM frame WHERE id=NEW.event_id
            ON CONFLICT(id) DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER anchor_frame BEFORE INSERT ON event_party FOR EACH ROW EXECUTE FUNCTION anchor_frame();
CREATE TRIGGER anchor_frame BEFORE INSERT ON document FOR EACH ROW EXECUTE FUNCTION anchor_frame();
CREATE TRIGGER anchor_frame BEFORE INSERT ON position FOR EACH ROW EXECUTE FUNCTION anchor_frame();
CREATE TRIGGER anchor_frame BEFORE INSERT ON measurement FOR EACH ROW EXECUTE FUNCTION anchor_frame();
END $install$;
REVOKE EXECUTE ON PROCEDURE install_monthly() FROM PUBLIC;
