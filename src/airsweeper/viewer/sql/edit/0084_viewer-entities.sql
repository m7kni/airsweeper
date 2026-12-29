-- Membership is an ordinary guarded edit, so undo, redo and backup have one source of truth.
CREATE VIEW entity AS SELECT subject AS identity,value#>>'{}' AS name,at FROM edit WHERE kind='entity';
CREATE INDEX entity_members ON edit ((value#>>'{}')) WHERE kind='entity';
