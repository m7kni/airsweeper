-- Only an empty copy can adopt this layout. Ordinary and monthly copies
-- share the same call table. Keep the check and table change under one lock.
LOCK TABLE radio.call IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (TABLE radio.call) OR EXISTS (
        SELECT FROM pg_attribute WHERE attrelid='radio.call'::regclass AND NOT attisdropped
        AND attname IN ('observed_encrypted','observed_available','restricted','historical_reason')
    ) THEN
        RAISE EXCEPTION 'reload calls into a new database';
    END IF;
END $$;

ALTER TABLE radio.call
    ADD COLUMN observed_encrypted boolean,
    ADD COLUMN observed_available boolean,
    ADD COLUMN restricted boolean NOT NULL,
    ADD COLUMN historical_reason text,
    ADD CONSTRAINT call_observations CHECK (
        (historical_reason IS NULL AND observed_encrypted IS NOT NULL AND observed_available IS NOT NULL)
        OR (historical_reason IS NOT NULL AND historical_reason='accepted_without_observations'
            AND observed_encrypted IS NULL AND observed_available IS NULL)
    );
