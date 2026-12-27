-- Summaries of the search copy. All of it can be rebuilt, so it is not backed up.
-- migrate.py runs this file once, inside the schema "viewer_derived".
-- Nothing here refers to the search copy with a key or a view, because that would hold up a load or a rebuild.
-- Counts by hour, frequency, type, check state and receiver are the loader's own: radio.recording_activity and
-- radio.burst_activity. They are not repeated here.
CREATE TABLE loaded (                         -- which load of a recording each refresh step has read
  step text NOT NULL, recording uuid NOT NULL,
  stamp text,                                 -- the load that its rows come from; none if it never worked
  at timestamptz NOT NULL DEFAULT now(),
  failed text, retry timestamptz,             -- the load that it could not read, and when to try that one again
  PRIMARY KEY (step,recording));
CREATE TABLE refreshed (                      -- one row per step
  step text PRIMARY KEY, stamp text,          -- for a step over all recordings: the loads that it has read
  at timestamptz);                            -- when it last matched the search copy

CREATE TABLE identity (                       -- numbers of our own: those of the search copy change on a reload
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, scheme text NOT NULL, value text NOT NULL,
  name text,                                  -- the owner's name for it
  rename_below bigint,                        -- search rows below this number may still have the old name
  UNIQUE (scheme,value));
CREATE INDEX identity_rename ON identity(id) WHERE rename_below IS NOT NULL;

CREATE TABLE channel (
  freq_hz bigint NOT NULL, protocol text NOT NULL, -- empty if it has no type
  kind text NOT NULL, events bigint NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
  best_snr_db real, PRIMARY KEY (freq_hz,protocol,kind));
-- By hour, because a day starts at another hour in another time zone.
CREATE TABLE party_hour (                     -- what one identity did
  recording uuid NOT NULL, hour timestamptz NOT NULL, identity bigint NOT NULL REFERENCES identity,
  role text NOT NULL, kind text NOT NULL, events int NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
  PRIMARY KEY (recording,hour,identity,role,kind));
CREATE INDEX party_hour_time ON party_hour(hour);
CREATE INDEX party_hour_who ON party_hour(identity,hour);
CREATE TABLE pair_hour (                      -- who talks to whom
  recording uuid NOT NULL, hour timestamptz NOT NULL, sender bigint NOT NULL REFERENCES identity,
  receiver bigint NOT NULL REFERENCES identity, -- a radio or a group
  kind text NOT NULL, events int NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
  PRIMARY KEY (recording,hour,sender,receiver,kind));
CREATE INDEX pair_hour_time ON pair_hour(hour);
CREATE INDEX pair_hour_sender ON pair_hour(sender,hour);
CREATE INDEX pair_hour_receiver ON pair_hour(receiver,hour);

-- One row per item worth finding by words. Until the refresh has seen a reload, a row can describe an item that has
-- gone. So a reader joins the item by recording and uid, and never trusts "event" alone.
CREATE TABLE search_item (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, recording uuid NOT NULL, uid uuid NOT NULL,
  event bigint NOT NULL,                      -- its number in the search copy, to leave out later arrivals
  t timestamptz NOT NULL, freq_hz bigint NOT NULL, kind text NOT NULL, protocol text NOT NULL,
  checked text NOT NULL, encrypted boolean NOT NULL,
  who bigint[] NOT NULL,                      -- numbers from "identity"
  text text, transcript text, identities text[] NOT NULL, names text[] NOT NULL,
  tags text[] NOT NULL, note text, title text NOT NULL, place text,
  heard text,                                 -- which transcript this row holds
  UNIQUE (recording,uid));
CREATE INDEX search_item_who ON search_item USING gin(who);
CREATE INDEX search_item_words ON search_item USING bm25(id,text,transcript,(identities::pdb.whitespace),names,tags,
  note,title,place,t,uid,recording,event,freq_hz,(kind::pdb.literal),(protocol::pdb.literal),(checked::pdb.literal),
  encrypted,who) WITH (key_field='id');

CREATE TABLE edits_seen (                     -- how far the search rows follow the history of edits
  one boolean PRIMARY KEY DEFAULT true CHECK (one),
  change bigint NOT NULL, change_set uuid);   -- the last change, and its set to notice a restored history
INSERT INTO edits_seen(change) VALUES (0);
CREATE TABLE attempt_seen (id bigint PRIMARY KEY, changed bigint NOT NULL);
