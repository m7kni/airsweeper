-- Stored with the picks. A null stamp means no calls on the day had a group.
ALTER TABLE day_page ADD COLUMN member_stamp text;
-- Older pages have no way to tell us which grouping they read.
UPDATE day_page SET due=now() WHERE due IS NULL AND (body->'counts'->>'call')::bigint>0;
