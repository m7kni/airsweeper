-- PostgreSQL has no id lookup for a plain join to the event view, so it reads every
-- event, frames included. OFFSET 0 keeps one lookup by id for each changed row,
-- whether event is a table or a view.
CREATE OR REPLACE FUNCTION days_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO dirty_day SELECT day,gen_random_uuid() FROM (
        SELECT DISTINCT (e.t AT TIME ZONE 'Europe/London')::date AS day
        FROM members m CROSS JOIN LATERAL (SELECT t FROM event WHERE id=m.call OFFSET 0) e) days
    ON CONFLICT(day) DO UPDATE SET revision=excluded.revision;
    IF FOUND THEN PERFORM pg_notify('viewer_load',''); END IF;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION missing_member() RETURNS trigger
LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    INSERT INTO regroup SELECT DISTINCT e.recording_id FROM removed_members m
        CROSS JOIN LATERAL (SELECT recording_id FROM event WHERE id=m.call OFFSET 0) e
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION transcript_call() RETURNS trigger
LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  DELETE FROM transcript t USING arrived a CROSS JOIN LATERAL (
      SELECT encrypted,event_key FROM event WHERE id=a.event_id OFFSET 0) e
    WHERE e.encrypted AND t.event_key=e.event_key;
  PERFORM transcript_join(ARRAY(SELECT event_id FROM arrived));
  RETURN NULL;
END $$;

-- The same for readings. A key starts with its event's uid, which is indexed.
CREATE OR REPLACE FUNCTION transcript_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path=radio,public AS $$
DECLARE calls bigint[];
BEGIN
  calls := ARRAY(SELECT e.id FROM (SELECT DISTINCT event_key FROM changed) c CROSS JOIN LATERAL (
    SELECT id FROM event WHERE uid=left(c.event_key,32)::uuid AND event_key=c.event_key
      AND kind='call' OFFSET 0) e);
  IF TG_OP<>'DELETE' THEN
    DELETE FROM transcript t USING unnest(calls) a(id) CROSS JOIN LATERAL (
        SELECT encrypted,event_key FROM event WHERE id=a.id OFFSET 0) e
      WHERE e.encrypted AND t.event_key=e.event_key;
  END IF;
  -- The models' rows replace a joined text saved by an earlier release.
  IF to_regclass('harvest_transcript') IS NOT NULL THEN
    DELETE FROM harvest_transcript WHERE event_key IN (SELECT event_key FROM changed);
  END IF;
  PERFORM transcript_join(calls);
  DELETE FROM document d USING event e WHERE d.event_id=e.id AND e.id=ANY(calls) AND d.part='transcript'
    AND NOT EXISTS(SELECT FROM transcript t WHERE t.event_key=e.event_key AND t.state='done');
  RETURN NULL;
END $$;
