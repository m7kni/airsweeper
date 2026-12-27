-- What each speech model made of each call. Automatic text only: nothing here has been checked by a person.
-- Rows are keyed by event_key, not by event, so replacing a recording keeps them and never waits for them.
CREATE TABLE transcript (
  event_key text NOT NULL, model text NOT NULL,   -- one row per call and model: a newer version replaces it
  version text NOT NULL, state text NOT NULL CHECK(state IN ('done','no speech','failed')),
  text text, language text, segments jsonb NOT NULL DEFAULT '[]',   -- times are seconds from the start of the audio
  score real,                                 -- the model's own scale. Never compare or average it across models
  failure text, attempts int NOT NULL,
  priority smallint NOT NULL,                 -- fixed order in the joined text, not a judgement on this call
  settings jsonb NOT NULL,
  run_started timestamptz NOT NULL,           -- when the model run that made it began
  loaded timestamptz NOT NULL DEFAULT now(),  -- when this content arrived here
  source text NOT NULL, digest text NOT NULL,
  PRIMARY KEY(event_key,model),
  CHECK((state='done')=(text IS NOT NULL)), CHECK((state='failed')=(failure IS NOT NULL)));
CREATE INDEX transcript_source ON transcript(source);
CREATE TABLE transcript_model (               -- the models a source is set to run, so that a missing reading can be named
  model text PRIMARY KEY, version text NOT NULL, protocols text[],   -- null: every type
  settings jsonb NOT NULL, run_started timestamptz NOT NULL, source text NOT NULL);

-- One searchable text per call. It changes no event or call row.
CREATE FUNCTION transcript_join(calls bigint[]) RETURNS void LANGUAGE sql SET search_path=radio,public AS $$
  INSERT INTO document(event_id,part,t,freq_hz,protocol_id,text,text_hash)
  SELECT id,'transcript',t,freq_hz,protocol_id,body,substr(encode(sha256(convert_to(body,'UTF8')),'hex'),1,32)::uuid
  FROM (SELECT e.id,e.t,e.freq_hz,e.protocol_id,'automatic, may contain mistakes'||chr(10)
      ||string_agg(r.model||' ('||r.version||') '||r.text,chr(10) ORDER BY r.priority,r.model) body
    FROM event e JOIN transcript r USING(event_key)
    WHERE e.id=ANY(calls) AND e.kind='call' AND NOT e.encrypted AND r.state='done' GROUP BY e.id) joined
  ON CONFLICT(event_id,part) DO UPDATE SET text=excluded.text,text_hash=excluded.text_hash
    WHERE document.text<>excluded.text
$$;
-- The database applies both rules itself, so no loader can skip them, including one from an older release:
-- an encrypted call keeps no transcript, and the joined text always follows the models' own rows.
CREATE FUNCTION transcript_changed() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
DECLARE calls bigint[];
BEGIN
  calls := ARRAY(SELECT e.id FROM event e JOIN (SELECT DISTINCT event_key FROM changed) c
    ON e.event_key=c.event_key AND e.uid=left(c.event_key,32)::uuid WHERE e.kind='call');
  IF TG_OP<>'DELETE' THEN
    DELETE FROM transcript t USING event e WHERE e.id=ANY(calls) AND e.encrypted AND t.event_key=e.event_key;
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
CREATE FUNCTION transcript_call() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  DELETE FROM transcript t USING event e,arrived a
    WHERE e.id=a.event_id AND e.encrypted AND t.event_key=e.event_key;
  PERFORM transcript_join(ARRAY(SELECT event_id FROM arrived));
  RETURN NULL;
END $$;
CREATE TRIGGER transcript_added AFTER INSERT ON transcript REFERENCING NEW TABLE AS changed
  FOR EACH STATEMENT EXECUTE FUNCTION transcript_changed();
CREATE TRIGGER transcript_updated AFTER UPDATE ON transcript REFERENCING NEW TABLE AS changed
  FOR EACH STATEMENT EXECUTE FUNCTION transcript_changed();
CREATE TRIGGER transcript_removed AFTER DELETE ON transcript REFERENCING OLD TABLE AS changed
  FOR EACH STATEMENT EXECUTE FUNCTION transcript_changed();
CREATE TRIGGER transcript_call AFTER INSERT ON call REFERENCING NEW TABLE AS arrived
  FOR EACH STATEMENT EXECUTE FUNCTION transcript_call();

-- Every call with every model that has read it or should. Waiting and not allowed are worked out when read,
-- so they are right as soon as a call loads.
CREATE VIEW call_transcript AS
 SELECT c.event_id,e.event_key,m.model,coalesce(t.version,m.version) AS version,
  CASE WHEN e.encrypted THEN 'not allowed' WHEN t.state IS NOT NULL THEN t.state
   WHEN c.mp3 IS NULL OR c.status='failed' THEN 'not allowed' ELSE 'waiting' END AS state,
  CASE WHEN e.encrypted THEN 'encrypted' WHEN t.state IS NOT NULL THEN t.failure
   WHEN c.mp3 IS NULL THEN 'no audio' WHEN c.status='failed' THEN 'bad audio' END AS reason,
  t.text,t.language,t.segments,t.score,t.attempts,t.settings,t.run_started,t.loaded
 FROM call c JOIN event e ON e.id=c.event_id LEFT JOIN protocol p ON p.id=e.protocol_id
 CROSS JOIN LATERAL (SELECT model,version FROM transcript_model WHERE protocols IS NULL OR p.name=ANY(protocols)
  UNION ALL SELECT r.model,r.version FROM transcript r WHERE r.event_key=e.event_key AND NOT EXISTS(
   SELECT FROM transcript_model x WHERE x.model=r.model AND (x.protocols IS NULL OR p.name=ANY(x.protocols)))) m
 LEFT JOIN transcript t ON t.event_key=e.event_key AND t.model=m.model AND NOT e.encrypted;
