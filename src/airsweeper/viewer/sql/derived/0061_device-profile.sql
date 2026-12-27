-- The new worker step rebuilds the totals, including any that missed a removal.
TRUNCATE device_total;
ALTER TABLE device_total ADD COLUMN freq_hz bigint, ADD COLUMN first_t timestamptz;
