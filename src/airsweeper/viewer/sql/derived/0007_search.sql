-- What the search service needs of the search rows. migrate.py runs this file once, inside "viewer_derived".
ALTER TABLE search_item ADD COLUMN corrected text[] NOT NULL DEFAULT '{}'; -- every value in the owner's corrections
DROP INDEX search_item_words;
CREATE INDEX search_item_words ON search_item USING bm25(id,text,transcript,(identities::pdb.whitespace),names,tags,
  note,title,place,corrected,t,uid,recording,event,freq_hz,(kind::pdb.literal),(protocol::pdb.literal),
  (checked::pdb.literal),encrypted,who) WITH (key_field='id');
-- The transcript now leaves out the names of the models, so every row is made again.
DELETE FROM loaded WHERE step='search';
