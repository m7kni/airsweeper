-- Existing readings stay in place. The worker fills measurements on refresh.
ALTER TABLE viewer_derived.unknown_signal
    ADD COLUMN occupied_hz real,
    ADD COLUMN line_hz real;
