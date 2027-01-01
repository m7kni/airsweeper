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
  UPDATE call SET status='encrypted-skip' FROM kept WHERE call.event_id=kept.id
$$;
CREATE FUNCTION encrypted_copy_call() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  PERFORM encrypted_copy_mark(ARRAY(SELECT event_id FROM arrived));
  -- The 0102 lookup migration replaces the marking function. Restore the
  -- ledger's reference here as well, so either version leaves clear audio intact.
  UPDATE call c SET mp3=m.mp3 FROM encrypted_copy m,event e,recording r
    WHERE c.event_id IN (SELECT event_id FROM arrived) AND e.id=c.event_id
    AND r.id=e.recording_id AND m.recording=r.uid AND m.event_key=e.event_key
    AND NOT m.encrypted AND c.mp3 IS NULL;
  RETURN NULL;
END $$;
CREATE TRIGGER encrypted_copy AFTER INSERT ON call REFERENCING NEW TABLE AS arrived
  FOR EACH STATEMENT EXECUTE FUNCTION encrypted_copy_call();
-- The 0102 lookup migration replaces encrypted_copy_mark. Catch its direct
-- calls too, not only inserts through encrypted_copy_call.
CREATE FUNCTION encrypted_copy_restore_audio() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  UPDATE call c SET mp3=m.mp3 FROM encrypted_copy m,event e,recording r
    WHERE c.event_id=new.event_id AND e.id=c.event_id
    AND r.id=e.recording_id AND m.recording=r.uid AND m.event_key=e.event_key
    AND NOT m.encrypted AND c.mp3 IS NULL AND m.mp3 IS NOT NULL;
  RETURN new;
END $$;
CREATE TRIGGER encrypted_copy_restore_audio AFTER UPDATE ON call
  FOR EACH ROW WHEN (new.mp3 IS NULL AND old.mp3 IS NOT NULL)
  EXECUTE FUNCTION encrypted_copy_restore_audio();
