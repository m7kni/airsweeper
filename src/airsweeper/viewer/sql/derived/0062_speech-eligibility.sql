-- Recount both message and call text, even when the recordings have not changed.
UPDATE loaded SET stamp=NULL WHERE step='text-coverage';
