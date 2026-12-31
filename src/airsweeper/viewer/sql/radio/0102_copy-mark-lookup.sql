-- PostgreSQL has no estimate for the calls in the array. A plain join to event can
-- then read every event once per call. OFFSET 0 keeps each lookup by id, and the
-- array of ids does the same for the update, whether event is a table or a view.
CREATE OR REPLACE FUNCTION encrypted_copy_mark(calls bigint[]) RETURNS void
LANGUAGE sql SET search_path=radio,public AS $$
  WITH kept AS (UPDATE encrypted_copy m SET status=c.status,mp3=c.mp3,encrypted=e.encrypted
    FROM call c CROSS JOIN LATERAL (
      SELECT id,recording_id,event_key,encrypted FROM event WHERE id=c.event_id OFFSET 0) e
    JOIN recording r ON r.id=e.recording_id
    WHERE c.event_id=ANY(calls) AND m.recording=r.uid AND m.event_key=e.event_key RETURNING e.id),
  marked AS (UPDATE event SET encrypted=true WHERE id=ANY(ARRAY(SELECT id FROM kept)))
  UPDATE call SET status='encrypted-skip',mp3=NULL FROM kept WHERE call.event_id=kept.id
$$;
