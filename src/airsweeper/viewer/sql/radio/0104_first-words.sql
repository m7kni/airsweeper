-- A document normally gets its id with the first words. If a model finished
-- with punctuation alone, the joined document already exists. Keep its BM25
-- key and record just these exceptions in the same order as new documents.
-- No scan or rewrite of existing readings is needed: inspect them before the
-- writer changes them. Like document ids, these numbers use the loader lock.
CREATE TABLE first_words (
    document_id bigint PRIMARY KEY REFERENCES document(id) ON DELETE CASCADE,
    arrival bigint NOT NULL UNIQUE DEFAULT nextval('document_id_seq')
);

CREATE FUNCTION first_words_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path=radio,pg_catalog AS $$
BEGIN
    -- An upsert first tries the insert trigger, even if it will do nothing.
    -- Only the update trigger may record the change of an existing model.
    IF TG_OP='INSERT' AND EXISTS (SELECT FROM transcript
        WHERE event_key=NEW.event_key AND model=NEW.model) THEN
        RETURN NEW;
    END IF;
    -- NULL means no finished model yet. The first one creates its own document.
    IF (SELECT bool_or(text ~ '[[:alnum:]]') FROM transcript
        WHERE event_key=NEW.event_key AND state='done') IS FALSE THEN
        INSERT INTO first_words(document_id)
        SELECT d.id FROM event e JOIN document d ON d.event_id=e.id
        WHERE e.uid=left(NEW.event_key,32)::uuid AND e.event_key=NEW.event_key
            AND e.kind='call' AND d.part='transcript'
        ON CONFLICT(document_id) DO UPDATE SET arrival=excluded.arrival;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER first_words_changed BEFORE INSERT OR UPDATE ON transcript
    FOR EACH ROW WHEN (NEW.state='done' AND NEW.text ~ '[[:alnum:]]')
    EXECUTE FUNCTION first_words_changed();
