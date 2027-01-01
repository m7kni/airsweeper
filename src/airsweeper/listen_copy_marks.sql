-- These decisions outlive the events. Reapply them before transcript_call runs.
CREATE TABLE encrypted_copy (
  recording uuid NOT NULL, event_key text NOT NULL,
  status text NOT NULL, mp3 text, encrypted boolean NOT NULL,
  marked timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(recording,event_key));
CREATE FUNCTION encrypted_copy_mark(calls bigint[]) RETURNS void LANGUAGE sql SET search_path=radio,public AS $$
  WITH kept AS (UPDATE encrypted_copy m SET status=c.status,mp3=c.mp3,encrypted=e.encrypted
    FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
    WHERE c.event_id=ANY(calls) AND m.recording=r.uid AND m.event_key=e.event_key RETURNING e.id),
  marked AS (UPDATE event SET encrypted=true FROM kept WHERE event.id=kept.id)
  UPDATE call SET status='encrypted-skip',mp3=NULL FROM kept WHERE call.event_id=kept.id
$$;
CREATE FUNCTION encrypted_copy_call() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  PERFORM encrypted_copy_mark(ARRAY(SELECT event_id FROM arrived));
  RETURN NULL;
END $$;
CREATE TRIGGER encrypted_copy AFTER INSERT ON call REFERENCING NEW TABLE AS arrived
  FOR EACH STATEMENT EXECUTE FUNCTION encrypted_copy_call();
