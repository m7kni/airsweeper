-- What the page of one identity counts. refresh/identities.py fills both tables, one recording at a time.
-- party_hour has a row for each role, so an item in which a radio has two roles is in it twice. Here each item of an
-- identity is in one row only, with all its roles. So a sum of "events" is a number of items.
CREATE TABLE identity_hour (
  recording uuid NOT NULL, hour timestamptz NOT NULL, identity bigint NOT NULL REFERENCES identity,
  roles text[] NOT NULL,                      -- sorted
  kind text NOT NULL, what text NOT NULL,     -- "what" says more than the kind: text, registration, status and so on
  events int NOT NULL, first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
  PRIMARY KEY (recording,hour,identity,kind,what,roles));
CREATE INDEX identity_hour_who ON identity_hour(identity,hour);
CREATE TABLE met_hour (                       -- which others the items of an identity name; each pair is here both ways round
  recording uuid NOT NULL, hour timestamptz NOT NULL, identity bigint NOT NULL REFERENCES identity,
  other bigint NOT NULL REFERENCES identity, kind text NOT NULL, events int NOT NULL,
  first_t timestamptz NOT NULL, last_t timestamptz NOT NULL,
  PRIMARY KEY (recording,hour,identity,other,kind));
CREATE INDEX met_hour_who ON met_hour(identity,hour);
