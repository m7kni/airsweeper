-- Marking a copy as encrypted changes publication, not the verified clear audio
-- reference. Keep the 0102 lookup plan and preserve the ledger's audio for
-- reload, regroup and undo. The shipped 0081_copy_marks baseline stays unchanged.
CREATE OR REPLACE FUNCTION radio.encrypted_copy_mark(calls bigint[]) RETURNS void
LANGUAGE sql SET search_path=radio,public AS $$
  WITH kept AS (UPDATE radio.encrypted_copy m SET status=c.status,mp3=c.mp3,encrypted=e.encrypted
    FROM radio.call c CROSS JOIN LATERAL (
      SELECT id,recording_id,event_key,encrypted FROM radio.event WHERE id=c.event_id OFFSET 0) e
    JOIN radio.recording r ON r.id=e.recording_id
    WHERE c.event_id=ANY(calls) AND m.recording=r.uid AND m.event_key=e.event_key RETURNING e.id),
  marked AS (UPDATE radio.event SET encrypted=true WHERE id=ANY(ARRAY(SELECT id FROM kept)))
  UPDATE radio.call SET status='encrypted-skip' FROM kept WHERE call.event_id=kept.id
$$;
CREATE OR REPLACE FUNCTION radio.encrypted_copy_call() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  PERFORM radio.encrypted_copy_mark(ARRAY(SELECT event_id FROM arrived));
  -- Restore the ledger's reference here as well, so either marking function
  -- leaves clear audio intact. Look up each arrived event by id rather than
  -- scanning the whole event view.
  WITH looked AS MATERIALIZED (
    SELECT a.event_id,e.recording_id,e.event_key
    FROM arrived a CROSS JOIN LATERAL (
      SELECT recording_id,event_key FROM radio.event WHERE id=a.event_id OFFSET 0) e
  )
  UPDATE radio.call c SET mp3=m.mp3 FROM looked l
    JOIN radio.recording r ON r.id=l.recording_id
    JOIN radio.encrypted_copy m ON m.recording=r.uid AND m.event_key=l.event_key
    WHERE c.event_id=l.event_id AND NOT m.encrypted AND c.mp3 IS NULL AND m.mp3 IS NOT NULL;
  RETURN NULL;
END $$;
CREATE OR REPLACE FUNCTION radio.encrypted_copy_restore_audio() RETURNS trigger LANGUAGE plpgsql SET search_path=radio,public AS $$
BEGIN
  WITH source AS MATERIALIZED (
    SELECT recording_id,event_key FROM radio.event WHERE id=NEW.event_id OFFSET 0
  )
  UPDATE radio.call c SET mp3=m.mp3 FROM source e
    JOIN radio.recording r ON r.id=e.recording_id
    JOIN radio.encrypted_copy m ON m.recording=r.uid AND m.event_key=e.event_key
    WHERE c.event_id=NEW.event_id AND NOT m.encrypted AND c.mp3 IS NULL AND m.mp3 IS NOT NULL;
  RETURN new;
END $$;
DROP TRIGGER IF EXISTS encrypted_copy_restore_audio ON radio.call;
CREATE TRIGGER encrypted_copy_restore_audio AFTER UPDATE ON radio.call
  FOR EACH ROW WHEN (new.mp3 IS NULL AND old.mp3 IS NOT NULL)
  EXECUTE FUNCTION radio.encrypted_copy_restore_audio();
