-- Rebuildable projections only. The identities themselves, receiver data and
-- user edits stay in place. Expand roles at read time; directed interactions
-- are a subset of occasions on which two identities met.
DROP TABLE recorded_band, party_hour, pair_hour;
TRUNCATE identity_hour, met_hour;
ALTER TABLE met_hour ADD COLUMN directed integer NOT NULL DEFAULT 0,
    ADD COLUMN sent_first timestamptz, ADD COLUMN sent_last timestamptz;
CREATE INDEX identity_time ON identity_hour(hour);
CREATE INDEX directed_sender ON met_hour(identity,hour) WHERE directed>0;
CREATE INDEX directed_receiver ON met_hour(other,hour) WHERE directed>0;
CREATE INDEX directed_time ON met_hour(hour) WHERE directed>0;
CREATE VIEW party_hour AS
    SELECT recording,hour,identity,role,kind,sum(events)::int AS events,
        min(first_t) AS first_t,max(last_t) AS last_t
    FROM identity_hour CROSS JOIN LATERAL unnest(roles) x(role) GROUP BY 1,2,3,4,5;
CREATE VIEW pair_hour AS
    SELECT recording,hour,identity AS sender,other AS receiver,kind,sum(directed)::int AS events,
        min(sent_first) AS first_t,max(sent_last) AS last_t
    FROM met_hour WHERE directed>0 GROUP BY 1,2,3,4,5;

-- One table for all whole-recording projections. The overview can take
-- channels and identities from the same scan, without multiplying counts.
DROP TABLE trunked_channel,trunked_party,trunked_pair,trunked_activity;
TRUNCATE trunked_hour;
CREATE TABLE trunked_total(
    recording uuid NOT NULL, projection text NOT NULL, kind text NOT NULL,
    n bigint NOT NULL, first_t timestamptz, last_t timestamptz,
    freq_hz bigint, system text, party_id bigint, encrypted boolean,
    sender bigint, recipient bigint, frame_type text, activity text
);
CREATE INDEX trunked_total_recording ON trunked_total(recording);
CREATE INDEX trunked_total_projection ON trunked_total(projection);
CREATE VIEW trunked_channel AS SELECT recording,freq_hz,system,kind,n,first_t,last_t
    FROM trunked_total WHERE projection='channel';
CREATE VIEW trunked_party AS SELECT recording,party_id,kind,encrypted,n,first_t,last_t
    FROM trunked_total WHERE projection='party';
CREATE VIEW trunked_pair AS SELECT recording,sender,recipient,kind,n,first_t,last_t
    FROM trunked_total WHERE projection='pair';
CREATE VIEW trunked_activity AS SELECT recording,frame_type,activity,kind,n
    FROM trunked_total WHERE projection='activity';
DELETE FROM loaded WHERE step='identities';
UPDATE loaded SET stamp=NULL,failed=NULL,retry=NULL WHERE step IN ('parties','trunked','trunked-totals');
DELETE FROM refreshed WHERE step IN ('parties','identities','trunked','trunked-totals');

-- Cross-schema grants run in one direction: the editor can read but not
-- acknowledge work in radio. A fresh viewer can always replay the ledger.
CREATE TABLE recording_seen(recording uuid PRIMARY KEY, revision uuid NOT NULL, words uuid, calls uuid);
CREATE TABLE day_seen_revision(day date PRIMARY KEY, revision uuid NOT NULL);
CREATE TABLE refresh_clock(one boolean PRIMARY KEY CHECK(one), revision uuid NOT NULL, models uuid);
INSERT INTO refresh_clock VALUES(true,gen_random_uuid(),NULL);
CREATE FUNCTION wake_refresh() RETURNS trigger LANGUAGE plpgsql SET search_path=viewer_derived,pg_catalog AS $$
BEGIN
    UPDATE refresh_clock SET revision=gen_random_uuid();
    RETURN NULL;
END $$;
CREATE TRIGGER loaded_changed AFTER INSERT OR UPDATE OR DELETE ON loaded
    FOR EACH ROW EXECUTE FUNCTION wake_refresh();

-- Hints only. Do not send content, keys or edit history to listeners.
CREATE FUNCTION changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('viewer_change', TG_ARGV[0]);
    RETURN NULL;
END $$;
CREATE TRIGGER job_progress AFTER INSERT OR UPDATE OR DELETE ON viewer.job
    FOR EACH ROW EXECUTE FUNCTION changed('job');
CREATE TRIGGER alert_count AFTER INSERT OR UPDATE OR DELETE ON viewer.follow
    FOR EACH ROW EXECUTE FUNCTION changed('alert');
CREATE TRIGGER arrivals AFTER INSERT OR UPDATE ON refreshed
    FOR EACH ROW EXECUTE FUNCTION changed('arrival');
