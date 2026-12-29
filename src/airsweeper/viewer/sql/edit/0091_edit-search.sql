-- Keep candidate words in step with edits, even before the next viewer refresh.
-- Index only scalar values, not JSON keys. The reader still checks leaf and
-- disclosure boundaries before accepting a correction.
CREATE FUNCTION edit_text(body jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
  SELECT string_agg(leaf #>> '{}', ' ')
  FROM jsonb_path_query(body, 'strict $.** ? (@.type() != "object" && @.type() != "array")') t(leaf)
$$;
ALTER TABLE edit ADD COLUMN search_id bigint GENERATED ALWAYS AS IDENTITY,
  ADD COLUMN search_text text GENERATED ALWAYS AS
    (CASE WHEN kind IN ('note','correction','name') THEN viewer.edit_text(value) END) STORED;
CREATE INDEX edit_words ON edit USING bm25(search_id,search_text) WITH (key_field='search_id');
CREATE INDEX tag_words ON tag USING bm25(id,name) WITH (key_field='id');
