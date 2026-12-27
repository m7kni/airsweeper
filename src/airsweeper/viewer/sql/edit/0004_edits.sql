-- The owner's edits. Nothing here can be rebuilt, so nothing here refers to the search copy.
-- migrate.py runs this file once, inside the schema "viewer".
CREATE TABLE item (                           -- one decoded item that has, or had, an edit
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, key text NOT NULL, recording uuid NOT NULL,
  kind text NOT NULL, protocol text, freq_hz bigint NOT NULL, t timestamptz NOT NULL, sample bigint,
  alone boolean NOT NULL,                     -- nothing like it was close by at the last check, so a new near match can be trusted
  event bigint NOT NULL,                      -- its last row number in the search copy, only to notice a reload
  state text NOT NULL DEFAULT 'linked' CHECK (state IN ('linked','look','kept')), reason text,
  UNIQUE (key,recording));
CREATE INDEX item_look ON item(id) WHERE state='look';
CREATE INDEX item_near ON item(recording,freq_hz,t);
CREATE TABLE tag (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL, made timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX tag_name ON tag(lower(name));

-- Every current value. A slot is a kind, a subject, a source and an item. A name has no item.
-- The subject is a tag's id, a corrected field or an identity. No row means no value.
CREATE TABLE edit (
  kind text NOT NULL, subject text NOT NULL, source text NOT NULL, item bigint REFERENCES item,
  value jsonb NOT NULL CHECK (jsonb_typeof(value)<>'null'), at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX edit_slot ON edit(kind,subject,source,coalesce(item,0));
CREATE INDEX edit_item ON edit(item);

CREATE TABLE job (
  seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, id uuid UNIQUE NOT NULL DEFAULT gen_random_uuid(),
  kind text NOT NULL, spec jsonb NOT NULL,
  state text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting','running','done','failed','cancelled')),
  progress bigint NOT NULL DEFAULT 0, total bigint, place bigint NOT NULL DEFAULT 0, -- where the next step starts
  result jsonb, error text, cancel boolean NOT NULL DEFAULT false,
  worker uuid, lease timestamptz, tries int NOT NULL DEFAULT 0, -- tries since the last step that worked
  made timestamptz NOT NULL DEFAULT now(), started timestamptz, finished timestamptz);
CREATE INDEX job_open ON job(seq) WHERE state IN ('waiting','running');

CREATE TABLE selection (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), made timestamptz NOT NULL DEFAULT now(), items bigint NOT NULL);
CREATE TABLE selection_item (
  selection uuid NOT NULL REFERENCES selection ON DELETE CASCADE, place bigint NOT NULL,
  key text NOT NULL, recording uuid NOT NULL,
  seen jsonb,                                 -- the item's edits when the list was made, by slot
  PRIMARY KEY (selection,place));

CREATE TABLE change_set (                     -- one action of the owner, a rule or the worker
  seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, id uuid UNIQUE NOT NULL DEFAULT gen_random_uuid(),
  at timestamptz NOT NULL DEFAULT now(), source text NOT NULL, edit jsonb NOT NULL,
  selection uuid REFERENCES selection, job uuid REFERENCES job(id)); -- the latest job that works on it
CREATE TABLE change (                         -- one value in one slot
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, change_set bigint NOT NULL REFERENCES change_set,
  kind text NOT NULL, subject text NOT NULL, source text NOT NULL, item bigint REFERENCES item,
  before jsonb, after jsonb,
  result text NOT NULL CHECK (result IN ('done','unchanged','undone')), -- "done" is in force
  problem text);                              -- why the last undo or redo left it alone
CREATE UNIQUE INDEX change_once ON change(change_set,kind,subject,source,coalesce(item,0));
CREATE INDEX change_slot ON change(kind,subject,source,coalesce(item,0),id);
CREATE INDEX change_result ON change(change_set,result,id);
CREATE INDEX change_problem ON change(change_set,id) WHERE problem IS NOT NULL;
CREATE INDEX change_link ON change((before->>'key')) WHERE kind='link';
CREATE TABLE failure (                        -- items that a bulk edit had to leave
  change_set bigint NOT NULL REFERENCES change_set, place bigint NOT NULL,
  key text NOT NULL, recording uuid NOT NULL, item bigint REFERENCES item, -- none if it never had an edit
  problem text NOT NULL, PRIMARY KEY (change_set,place));
CREATE TABLE attempt (                        -- each time a set was undone or redone
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, change_set bigint NOT NULL REFERENCES change_set,
  at timestamptz NOT NULL DEFAULT now(), action text NOT NULL CHECK (action IN ('undo','redo')),
  changed bigint NOT NULL DEFAULT 0, remaining bigint NOT NULL DEFAULT 0);
CREATE INDEX attempt_set ON attempt(change_set,id);

-- Every key that leads to an item: its own, and those it had before a link. The newest link wins.
CREATE VIEW known_key AS SELECT key,recording,id AS item,NULL::bigint AS link FROM item
  UNION ALL SELECT before->>'key',(before->>'recording')::uuid,item,id FROM change WHERE kind='link' AND result='done';

-- What readers join on.
CREATE VIEW item_tag AS SELECT i.key,i.recording,t.id AS tag,t.name,e.source,e.at
  FROM edit e JOIN item i ON i.id=e.item JOIN tag t ON t.id::text=e.subject WHERE e.kind='tag';
CREATE VIEW note AS SELECT i.key,i.recording,e.value#>>'{}' AS text,e.at
  FROM edit e JOIN item i ON i.id=e.item WHERE e.kind='note';
CREATE VIEW favourite AS SELECT i.key,i.recording,e.at
  FROM edit e JOIN item i ON i.id=e.item WHERE e.kind='favourite';
CREATE VIEW correction AS SELECT i.key,i.recording,e.subject AS field,e.value,e.at
  FROM edit e JOIN item i ON i.id=e.item WHERE e.kind='correction';
CREATE VIEW name AS SELECT e.subject AS identity,e.value#>>'{}' AS name,e.at FROM edit e WHERE e.kind='name';
