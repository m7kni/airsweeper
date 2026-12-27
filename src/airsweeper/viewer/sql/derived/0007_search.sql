-- A transcript in a search row now leaves out the names of the models, so every row is made again.
DELETE FROM loaded WHERE step='search';
