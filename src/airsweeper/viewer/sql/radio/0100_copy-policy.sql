-- A copy decision outlives the current reading, not its media reference.
-- Keep the column for existing readers. No recording or decision is removed.
DO $upgrade$
BEGIN
    IF to_regclass('radio.encrypted_copy') IS NULL THEN
        IF EXISTS (SELECT FROM radio.migration WHERE name='0081_copy_marks')
           OR to_regprocedure('radio.encrypted_copy_mark(bigint[])') IS NOT NULL THEN
            RAISE EXCEPTION 'missing call copy marks; restore the database';
        END IF;
        -- Earlier installations create the ledger on the first operator mark.
        -- Preserve that lifecycle and finish the mark in the same transaction.
        CREATE FUNCTION finish_copy_mark() RETURNS trigger LANGUAGE plpgsql
            SET search_path=radio,public AS $body$
        BEGIN
            IF to_regclass('radio.encrypted_copy') IS NOT NULL THEN
                UPDATE encrypted_copy m SET mp3=NULL FROM event e JOIN recording r ON r.id=e.recording_id
                WHERE e.id=NEW.event_id AND r.uid=m.recording AND m.event_key=e.event_key
                    AND m.mp3 IS NOT NULL;
            END IF;
            UPDATE event SET fields=fields-'file'-'mp3' WHERE id=NEW.event_id AND encrypted
                AND fields ?| ARRAY['file','mp3'];
            RETURN NULL;
        END $body$;
        CREATE TRIGGER finish_copy_mark AFTER UPDATE OF status ON call
            FOR EACH ROW WHEN (NEW.status='encrypted-skip') EXECUTE FUNCTION finish_copy_mark();
        RETURN;
    END IF;

    IF to_regprocedure('radio.encrypted_copy_mark(bigint[])') IS NULL OR NOT EXISTS (
        SELECT FROM pg_trigger WHERE tgrelid='radio.call'::regclass AND tgname='encrypted_copy'
            AND tgfoid=to_regprocedure('radio.encrypted_copy_call()') AND tgenabled IN ('A','O')
    ) THEN
        RAISE EXCEPTION 'missing call copy marks or trigger; restore the database';
    END IF;
    UPDATE encrypted_copy SET mp3=NULL WHERE mp3 IS NOT NULL;
    ALTER TABLE encrypted_copy ADD CONSTRAINT copy_without_media CHECK (mp3 IS NULL);
    CREATE OR REPLACE FUNCTION encrypted_copy_mark(calls bigint[]) RETURNS void
        LANGUAGE sql SET search_path=radio,public AS $body$
        WITH kept AS (
            UPDATE encrypted_copy m SET status=c.status,mp3=NULL,encrypted=e.encrypted
            FROM call c JOIN event e ON e.id=c.event_id JOIN recording r ON r.id=e.recording_id
            WHERE c.event_id=ANY(calls) AND m.recording=r.uid AND m.event_key=e.event_key
            RETURNING e.id
        ), marked AS (
            UPDATE event SET encrypted=true,fields=fields-'file'-'mp3'
            FROM kept WHERE event.id=kept.id
        )
        UPDATE call SET status='encrypted-skip',mp3=NULL FROM kept WHERE call.event_id=kept.id
    $body$;
END $upgrade$;

UPDATE call c SET mp3=NULL FROM event e WHERE c.event_id=e.id AND e.kind='call'
    AND e.encrypted AND c.mp3 IS NOT NULL;
UPDATE event SET fields=fields-'file'-'mp3' WHERE kind='call' AND encrypted
    AND fields ?| ARRAY['file','mp3'];
